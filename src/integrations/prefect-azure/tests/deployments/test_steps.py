import os
from pathlib import Path
from unittest.mock import ANY, MagicMock, call

import pytest
from azure.identity import ClientSecretCredential, DefaultAzureCredential
from azure.storage.blob import ContainerClient
from prefect_azure.deployments.steps import (
    _get_azure_credential,
    pull_from_azure_blob_storage,
    push_to_azure_blob_storage,
)


@pytest.fixture
def container_client_mock():
    return MagicMock(spec=ContainerClient)


@pytest.fixture
def default_azure_credential_mock():
    return MagicMock(spec=DefaultAzureCredential)


@pytest.fixture
def client_secret_credential_mock():
    return MagicMock(spec=ClientSecretCredential)


@pytest.fixture
def mock_azure_blob_storage(
    monkeypatch, container_client_mock, default_azure_credential_mock
):
    monkeypatch.setattr(
        "prefect_azure.deployments.steps.ContainerClient",
        container_client_mock,
    )
    monkeypatch.setattr(
        "prefect_azure.deployments.steps.DefaultAzureCredential",
        default_azure_credential_mock,
    )


@pytest.fixture
def mock_azure_blob_storage_with_spn(
    monkeypatch,
    container_client_mock,
    default_azure_credential_mock,
    client_secret_credential_mock,
):
    monkeypatch.setattr(
        "prefect_azure.deployments.steps.ContainerClient",
        container_client_mock,
    )
    monkeypatch.setattr(
        "prefect_azure.deployments.steps.DefaultAzureCredential",
        default_azure_credential_mock,
    )
    monkeypatch.setattr(
        "prefect_azure.deployments.steps.ClientSecretCredential",
        client_secret_credential_mock,
    )


@pytest.fixture
def tmp_files(tmp_path: Path):
    files = [
        "testfile1.txt",
        "testfile2.txt",
        "testfile3.txt",
        "testdir1/testfile4.txt",
        "testdir2/testfile5.txt",
    ]

    (tmp_path / ".prefectignore").write_text(
        """
    testdir1/*
    .prefectignore
    """
    )

    for file in files:
        filepath = tmp_path / file
        filepath.parent.mkdir(parents=True, exist_ok=True)
        filepath.write_text("Sample text")

    return tmp_path


class TestPush:
    @pytest.mark.usefixtures("mock_azure_blob_storage")
    def test_push_to_azure_blob_storage_with_connection_string(
        self, tmp_files: Path, container_client_mock: MagicMock
    ):
        container = "test-container"
        folder = "test-folder"
        credentials = {"connection_string": "fake_connection_string"}

        os.chdir(tmp_files)

        push_to_azure_blob_storage(container, folder, credentials)

        container_client_mock.from_connection_string.assert_called_once_with(
            credentials["connection_string"], container_name=container
        )

        upload_blob_mock = (
            container_client_mock.from_connection_string.return_value.__enter__.return_value.upload_blob  # noqa
        )

        upload_blob_mock.assert_has_calls(
            [
                call(
                    f"{folder}/testfile1.txt",
                    ANY,
                    overwrite=True,
                ),
                call(
                    f"{folder}/testfile2.txt",
                    ANY,
                    overwrite=True,
                ),
                call(
                    f"{folder}/testfile3.txt",
                    ANY,
                    overwrite=True,
                ),
                call(
                    f"{folder}/testdir2/testfile5.txt",
                    ANY,
                    overwrite=True,
                ),
            ],
            any_order=True,
        )

        assert all(
            [
                open(call[1][1].name).read() == "Sample text"
                for call in upload_blob_mock.mock_calls
            ]
        )

    @pytest.mark.usefixtures("mock_azure_blob_storage")
    def test_push_to_azure_blob_storage_with_account_url(
        self, tmp_files: Path, container_client_mock: MagicMock
    ):
        container = "test-container"
        folder = "test-folder"
        credentials = {"account_url": "https://fake_account_url.blob.core.windows.net/"}

        os.chdir(tmp_files)

        push_to_azure_blob_storage(container, folder, credentials)

        container_client_mock.assert_called_once_with(
            account_url=credentials["account_url"],
            container_name=container,
            credential=ANY,
        )

        upload_blob_mock = (
            container_client_mock.return_value.__enter__.return_value.upload_blob
        )

        upload_blob_mock.assert_has_calls(
            [
                call(
                    f"{folder}/testfile1.txt",
                    ANY,
                    overwrite=True,
                ),
                call(
                    f"{folder}/testfile2.txt",
                    ANY,
                    overwrite=True,
                ),
                call(
                    f"{folder}/testfile3.txt",
                    ANY,
                    overwrite=True,
                ),
                call(
                    f"{folder}/testdir2/testfile5.txt",
                    ANY,
                    overwrite=True,
                ),
            ],
            any_order=True,
        )

        assert all(
            [
                open(call[1][1].name).read() == "Sample text"
                for call in upload_blob_mock.mock_calls
            ]
        )

    @pytest.mark.usefixtures("mock_azure_blob_storage")
    def test_push_to_azure_blob_storage_missing_credentials(self, tmp_files: Path):
        container = "test-container"
        folder = "test-folder"
        credentials = {}

        os.chdir(tmp_files)

        with pytest.raises(
            ValueError,
            match="Credentials must contain either connection_string or account_url",
        ):
            push_to_azure_blob_storage(container, folder, credentials)

    @pytest.mark.usefixtures("mock_azure_blob_storage")
    def test_push_to_azure_blob_storage_both_credentials_provided(
        self, tmp_files: Path, container_client_mock: MagicMock
    ):
        """connection_string should take precedence over account_url"""
        container = "test-container"
        folder = "test-folder"
        credentials = {
            "account_url": "https://fake_account_url.blob.core.windows.net/",
            "connection_string": "fake_connection_string",
        }

        os.chdir(tmp_files)

        push_to_azure_blob_storage(container, folder, credentials)

        container_client_mock.from_connection_string.assert_called_once_with(
            credentials["connection_string"], container_name=container
        )

        upload_blob_mock = (
            container_client_mock.from_connection_string.return_value.__enter__.return_value.upload_blob  # noqa
        )

        upload_blob_mock.assert_has_calls(
            [
                call(
                    f"{folder}/testfile1.txt",
                    ANY,
                    overwrite=True,
                ),
                call(
                    f"{folder}/testfile2.txt",
                    ANY,
                    overwrite=True,
                ),
                call(
                    f"{folder}/testfile3.txt",
                    ANY,
                    overwrite=True,
                ),
                call(
                    f"{folder}/testdir2/testfile5.txt",
                    ANY,
                    overwrite=True,
                ),
            ],
            any_order=True,
        )

        assert all(
            [
                open(call[1][1].name).read() == "Sample text"
                for call in upload_blob_mock.mock_calls
            ]
        )

    @pytest.mark.usefixtures("mock_azure_blob_storage")
    def test_push_to_azure_blob_storage_trailing_slash_in_folder(
        self, tmp_files: Path, container_client_mock: MagicMock
    ):
        container = "test-container"
        folder = "test-folder/"
        credentials = {"connection_string": "fake_connection_string"}

        os.chdir(tmp_files)

        push_to_azure_blob_storage(container, folder, credentials)

        upload_blob_mock = (
            container_client_mock.from_connection_string.return_value.__enter__.return_value.upload_blob  # noqa
        )

        # Assert that the trailing slash is properly handled
        upload_blob_mock.assert_has_calls(
            [
                call(
                    "test-folder/testfile1.txt",
                    ANY,
                    overwrite=True,
                ),
                # ... repeat for other files
            ],
            any_order=True,
        )

    @pytest.mark.usefixtures("mock_azure_blob_storage")
    def test_push_to_azure_blob_storage_no_folder_provided(
        self, tmp_files: Path, container_client_mock: MagicMock
    ):
        container = "test-container"
        credentials = {"connection_string": "fake_connection_string"}

        os.chdir(tmp_files)

        push_to_azure_blob_storage(container, "", credentials)

        upload_blob_mock = (
            container_client_mock.from_connection_string.return_value.__enter__.return_value.upload_blob  # noqa
        )

        # Assert that the files are uploaded to the root of the container
        upload_blob_mock.assert_has_calls(
            [
                call(
                    "testfile1.txt",
                    ANY,
                    overwrite=True,
                ),
                # ... repeat for other files
            ],
            any_order=True,
        )


class TestPull:
    @pytest.mark.usefixtures("mock_azure_blob_storage")
    def test_pull_rejects_destination_outside_working_directory(
        self, tmp_path, monkeypatch, container_client_mock
    ):
        workspace = tmp_path / "workspace"
        workspace.mkdir()
        outside = tmp_path / "outside"
        outside.mkdir()
        (workspace / "linked").symlink_to(outside, target_is_directory=True)
        monkeypatch.chdir(workspace)
        blob = MagicMock(name="blob", metadata=None)
        blob.name = "deployment/linked/nested/flow.py"
        client = container_client_mock.from_connection_string().__enter__()
        client.list_blobs.return_value = [blob]

        with pytest.raises(ValueError, match="destination must be inside"):
            pull_from_azure_blob_storage(
                "container", "deployment", {"connection_string": "placeholder"}
            )

        assert not list(outside.iterdir())
        client.download_blob.assert_not_called()

    @pytest.mark.usefixtures("mock_azure_blob_storage")
    def test_pull_preserves_nested_paths(
        self, tmp_path, monkeypatch, container_client_mock
    ):
        monkeypatch.chdir(tmp_path)
        blob = MagicMock(name="blob", metadata=None)
        blob.name = "deployment/nested/flow.py"
        client = container_client_mock.from_connection_string().__enter__()
        client.list_blobs.return_value = [blob]
        client.download_blob.return_value.readinto.side_effect = lambda stream: (
            stream.write(b"flow contents")
        )

        pull_from_azure_blob_storage(
            "container", "deployment", {"connection_string": "placeholder"}
        )

        assert (tmp_path / "nested" / "flow.py").read_bytes() == b"flow contents"

    @pytest.mark.usefixtures("mock_azure_blob_storage")
    def test_pull_ignores_sibling_prefix(
        self, tmp_path, monkeypatch, container_client_mock
    ):
        monkeypatch.chdir(tmp_path)
        blobs = []
        for name in [
            "deployment/flow.py",
            "deployment-old/flow.py",
            "deployment-old\\flow.py",
        ]:
            blob = MagicMock(metadata=None)
            blob.name = name
            blobs.append(blob)
        client = container_client_mock.from_connection_string().__enter__()
        client.list_blobs.side_effect = lambda name_starts_with, include: [
            blob for blob in blobs if blob.name.startswith(name_starts_with)
        ]

        pull_from_azure_blob_storage(
            "container", "deployment", {"connection_string": "placeholder"}
        )

        client.download_blob.assert_called_once_with(blobs[0])
        assert (tmp_path / "flow.py").exists()

    @pytest.mark.parametrize(
        "folder, expected",
        [("deployment", "nested/flow.py"), ("deployment\\nested", "flow.py")],
    )
    @pytest.mark.usefixtures("mock_azure_blob_storage")
    def test_pull_includes_blobs_pushed_from_windows(
        self, tmp_path, monkeypatch, container_client_mock, folder, expected
    ):
        monkeypatch.chdir(tmp_path)
        blob = MagicMock(metadata=None)
        blob.name = "deployment\\nested\\flow.py"
        client = container_client_mock.from_connection_string().__enter__()
        client.list_blobs.side_effect = lambda name_starts_with, include: (
            [blob] if blob.name.startswith(name_starts_with) else []
        )

        pull_from_azure_blob_storage(
            "container", folder, {"connection_string": "placeholder"}
        )

        client.download_blob.assert_called_once_with(blob)
        assert (tmp_path / expected).exists()

    @pytest.mark.usefixtures("mock_azure_blob_storage")
    def test_pull_from_azure_blob_storage_with_connection_string(
        self, tmp_path, container_client_mock
    ):
        container = "test-container"
        folder = "test-folder"
        credentials = {"connection_string": "fake_connection_string"}

        os.chdir(tmp_path)

        blob_mock = MagicMock()
        blob_mock.name = f"{folder}/sample_file.txt"

        mock_context_client = (
            container_client_mock.from_connection_string.return_value.__enter__.return_value  # noqa
        )
        mock_context_client.list_blobs.return_value = [blob_mock]

        pull_from_azure_blob_storage(container, folder, credentials)

        mock_context_client.list_blobs.assert_called_once_with(
            name_starts_with=folder, include=["metadata"]
        )
        mock_context_client.download_blob.assert_called_once_with(blob_mock)

        expected_file = tmp_path / "sample_file.txt"
        assert expected_file.exists()

    @pytest.mark.usefixtures("mock_azure_blob_storage")
    def test_pull_from_azure_blob_storage_with_account_url(
        self, tmp_path, container_client_mock
    ):
        container = "test-container"
        folder = "test-folder"
        credentials = {"account_url": "https://fake_account_url.blob.core.windows.net/"}

        os.chdir(tmp_path)

        blob_mock = MagicMock()
        blob_mock.name = f"{folder}/sample_file.txt"

        mock_context_client = container_client_mock.return_value.__enter__.return_value
        mock_context_client.list_blobs.return_value = [blob_mock]

        pull_from_azure_blob_storage(container, folder, credentials)

        container_client_mock.assert_called_once_with(
            account_url=credentials["account_url"],
            container_name=container,
            credential=ANY,
        )

        mock_context_client.list_blobs.assert_called_once_with(
            name_starts_with=folder, include=["metadata"]
        )
        mock_context_client.download_blob.assert_called_once_with(blob_mock)

        expected_file = tmp_path / "sample_file.txt"
        assert expected_file.exists()

    @pytest.mark.usefixtures("mock_azure_blob_storage")
    def test_pull_to_azure_blob_storage_missing_credentials(self, tmp_files: Path):
        container = "test-container"
        folder = "test-folder"
        credentials = {}

        os.chdir(tmp_files)

        with pytest.raises(
            ValueError,
            match="Credentials must contain either connection_string or account_url",
        ):
            pull_from_azure_blob_storage(container, folder, credentials)

    @pytest.mark.usefixtures("mock_azure_blob_storage")
    def test_pull_from_azure_blob_storage_both_credentials_provided(
        self, tmp_files: Path, container_client_mock
    ):
        """connection_string should take precedence over account_url"""
        container = "test-container"
        folder = "test-folder"
        credentials = {
            "account_url": "https://fake_account_url.blob.core.windows.net/",
            "connection_string": "fake_connection_string",
        }

        os.chdir(tmp_files)

        blob_mock = MagicMock()
        blob_mock.name = f"{folder}/sample_file.txt"

        mock_context_client = (
            container_client_mock.from_connection_string.return_value.__enter__.return_value  # noqa
        )
        mock_context_client.list_blobs.return_value = [blob_mock]

        pull_from_azure_blob_storage(container, folder, credentials)

        mock_context_client.list_blobs.assert_called_once_with(
            name_starts_with=folder, include=["metadata"]
        )
        mock_context_client.download_blob.assert_called_once_with(blob_mock)

        expected_file = tmp_files / "sample_file.txt"
        assert expected_file.exists()

    @pytest.mark.usefixtures("mock_azure_blob_storage")
    def test_pull_from_azure_blob_storage_trailing_slash_in_folder(
        self, tmp_path, container_client_mock
    ):
        container = "test-container"
        folder = "test-folder/"
        credentials = {"connection_string": "fake_connection_string"}

        os.chdir(tmp_path)

        blob_mock = MagicMock()
        blob_mock.name = "test-folder/sample_file.txt"

        mock_context_client = (
            container_client_mock.from_connection_string.return_value.__enter__.return_value  # noqa
        )
        mock_context_client.list_blobs.return_value = [blob_mock]

        pull_from_azure_blob_storage(container, folder, credentials)

        # Assert that the trailing slash is properly handled
        mock_context_client.list_blobs.assert_called_once_with(
            name_starts_with="test-folder/", include=["metadata"]
        )
        mock_context_client.download_blob.assert_called_once_with(blob_mock)

        expected_file = tmp_path / "sample_file.txt"
        assert expected_file.exists()

    @pytest.mark.usefixtures("mock_azure_blob_storage")
    def test_pull_from_azure_blob_storage_no_folder_provided(
        self, tmp_path, container_client_mock
    ):
        container = "test-container"
        credentials = {"connection_string": "fake_connection_string"}

        os.chdir(tmp_path)

        blob_mock = MagicMock()
        blob_mock.name = "sample_file.txt"

        mock_context_client = (
            container_client_mock.from_connection_string.return_value.__enter__.return_value  # noqa
        )
        mock_context_client.list_blobs.return_value = [blob_mock]

        pull_from_azure_blob_storage(container, "", credentials)

        # Assert that the files are downloaded from the root of the container
        mock_context_client.list_blobs.assert_called_once_with(
            name_starts_with="", include=["metadata"]
        )
        mock_context_client.download_blob.assert_called_once_with(blob_mock)

        expected_file = tmp_path / "sample_file.txt"
        assert expected_file.exists()

    @pytest.mark.usefixtures("mock_azure_blob_storage")
    def test_pull_skips_blobs_with_trailing_slash(
        self, tmp_path, container_client_mock
    ):
        container = "test-container"
        folder = "test-folder"
        credentials = {"connection_string": "fake_connection_string"}

        os.chdir(tmp_path)

        dir_blob = MagicMock()
        dir_blob.name = f"{folder}/subdir/"
        dir_blob.metadata = None

        file_blob = MagicMock()
        file_blob.name = f"{folder}/sample_file.txt"
        file_blob.metadata = None

        mock_context_client = (
            container_client_mock.from_connection_string.return_value.__enter__.return_value  # noqa
        )
        mock_context_client.list_blobs.return_value = [dir_blob, file_blob]

        pull_from_azure_blob_storage(container, folder, credentials)

        mock_context_client.download_blob.assert_called_once_with(file_blob)

    @pytest.mark.usefixtures("mock_azure_blob_storage")
    def test_pull_skips_adls2_directory_blobs(self, tmp_path, container_client_mock):
        container = "test-container"
        folder = "test-folder"
        credentials = {"connection_string": "fake_connection_string"}

        os.chdir(tmp_path)

        dir_blob = MagicMock()
        dir_blob.name = f"{folder}/subdir"
        dir_blob.metadata = {"hdi_isfolder": "true"}

        file_blob = MagicMock()
        file_blob.name = f"{folder}/sample_file.txt"
        file_blob.metadata = None

        mock_context_client = (
            container_client_mock.from_connection_string.return_value.__enter__.return_value  # noqa
        )
        mock_context_client.list_blobs.return_value = [dir_blob, file_blob]

        pull_from_azure_blob_storage(container, folder, credentials)

        mock_context_client.download_blob.assert_called_once_with(file_blob)


class TestGetAzureCredential:
    def test_get_azure_credential_with_all_spn_fields(
        self, monkeypatch, client_secret_credential_mock
    ):
        monkeypatch.setattr(
            "prefect_azure.deployments.steps.ClientSecretCredential",
            client_secret_credential_mock,
        )

        credentials = {
            "tenant_id": "test-tenant-id",
            "client_id": "test-client-id",
            "client_secret": "test-client-secret",
        }

        result = _get_azure_credential(credentials)

        client_secret_credential_mock.assert_called_once_with(
            tenant_id="test-tenant-id",
            client_id="test-client-id",
            client_secret="test-client-secret",
        )
        assert result == client_secret_credential_mock.return_value

    def test_get_azure_credential_with_no_spn_fields(
        self, monkeypatch, default_azure_credential_mock
    ):
        monkeypatch.setattr(
            "prefect_azure.deployments.steps.DefaultAzureCredential",
            default_azure_credential_mock,
        )

        credentials = {}

        result = _get_azure_credential(credentials)

        default_azure_credential_mock.assert_called_once_with()
        assert result == default_azure_credential_mock.return_value

    def test_get_azure_credential_with_partial_spn_fields(
        self, monkeypatch, default_azure_credential_mock
    ):
        monkeypatch.setattr(
            "prefect_azure.deployments.steps.DefaultAzureCredential",
            default_azure_credential_mock,
        )

        credentials = {
            "tenant_id": "test-tenant-id",
            "client_id": "test-client-id",
        }

        result = _get_azure_credential(credentials)

        default_azure_credential_mock.assert_called_once_with()
        assert result == default_azure_credential_mock.return_value


class TestPushWithSPN:
    @pytest.mark.usefixtures("mock_azure_blob_storage_with_spn")
    def test_push_to_azure_blob_storage_with_spn_credentials(
        self,
        tmp_files: Path,
        container_client_mock: MagicMock,
        client_secret_credential_mock: MagicMock,
    ):
        container = "test-container"
        folder = "test-folder"
        credentials = {
            "account_url": "https://fake_account_url.blob.core.windows.net/",
            "tenant_id": "test-tenant-id",
            "client_id": "test-client-id",
            "client_secret": "test-client-secret",
        }

        os.chdir(tmp_files)

        push_to_azure_blob_storage(container, folder, credentials)

        client_secret_credential_mock.assert_called_once_with(
            tenant_id="test-tenant-id",
            client_id="test-client-id",
            client_secret="test-client-secret",
        )

        container_client_mock.assert_called_once_with(
            account_url=credentials["account_url"],
            container_name=container,
            credential=client_secret_credential_mock.return_value,
        )

        upload_blob_mock = (
            container_client_mock.return_value.__enter__.return_value.upload_blob
        )

        upload_blob_mock.assert_has_calls(
            [
                call(
                    f"{folder}/testfile1.txt",
                    ANY,
                    overwrite=True,
                ),
                call(
                    f"{folder}/testfile2.txt",
                    ANY,
                    overwrite=True,
                ),
                call(
                    f"{folder}/testfile3.txt",
                    ANY,
                    overwrite=True,
                ),
                call(
                    f"{folder}/testdir2/testfile5.txt",
                    ANY,
                    overwrite=True,
                ),
            ],
            any_order=True,
        )


class TestPullWithSPN:
    @pytest.mark.usefixtures("mock_azure_blob_storage_with_spn")
    def test_pull_from_azure_blob_storage_with_spn_credentials(
        self,
        tmp_path,
        container_client_mock: MagicMock,
        client_secret_credential_mock: MagicMock,
    ):
        container = "test-container"
        folder = "test-folder"
        credentials = {
            "account_url": "https://fake_account_url.blob.core.windows.net/",
            "tenant_id": "test-tenant-id",
            "client_id": "test-client-id",
            "client_secret": "test-client-secret",
        }

        os.chdir(tmp_path)

        blob_mock = MagicMock()
        blob_mock.name = f"{folder}/sample_file.txt"

        mock_context_client = container_client_mock.return_value.__enter__.return_value
        mock_context_client.list_blobs.return_value = [blob_mock]

        pull_from_azure_blob_storage(container, folder, credentials)

        client_secret_credential_mock.assert_called_once_with(
            tenant_id="test-tenant-id",
            client_id="test-client-id",
            client_secret="test-client-secret",
        )

        container_client_mock.assert_called_once_with(
            account_url=credentials["account_url"],
            container_name=container,
            credential=client_secret_credential_mock.return_value,
        )

        mock_context_client.list_blobs.assert_called_once_with(
            name_starts_with=folder, include=["metadata"]
        )
        mock_context_client.download_blob.assert_called_once_with(blob_mock)

        expected_file = tmp_path / "sample_file.txt"
        assert expected_file.exists()
