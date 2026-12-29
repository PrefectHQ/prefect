import json
import os
from pathlib import Path, PurePosixPath
from unittest.mock import MagicMock

import pytest
from prefect_gcp.deployments.steps import pull_from_gcs, push_to_gcs

from prefect.utilities.filesystem import relative_path_to_current_platform


@pytest.fixture
def mock_credentials(monkeypatch):
    mock_credentials = MagicMock(name="MockGoogleCredentials")
    mock_authenticated_credentials = MagicMock(token="my-token")
    mock_credentials.from_service_account_info = mock_authenticated_credentials
    mock_credentials.from_service_account_file = mock_authenticated_credentials
    monkeypatch.setattr(
        "prefect_gcp.deployments.steps.Credentials",  # noqa
        mock_credentials,
    )
    mock_auth = MagicMock()
    mock_auth.default.return_value = (mock_authenticated_credentials, "project")
    monkeypatch.setattr(
        "prefect_gcp.deployments.steps.google.auth",  # noqa
        mock_auth,
    )
    return mock_credentials


@pytest.fixture
def gcs_setup(monkeypatch, mock_credentials):
    mocked_storage_client = MagicMock()
    mocked_bucket = MagicMock()
    mocked_blob = MagicMock()

    mocked_storage_client.bucket.return_value = mocked_bucket
    mocked_bucket.blob.return_value = mocked_blob

    monkeypatch.setattr(
        "prefect_gcp.deployments.steps.StorageClient",
        MagicMock(return_value=mocked_storage_client),
    )
    yield mocked_storage_client, mocked_bucket, mocked_blob


@pytest.fixture
def tmp_files(tmp_path: Path):
    files = [
        "testfile1.txt",
        "testfile2.txt",
        "testfile3.txt",
        "testdir1/testfile4.txt",
        "testdir2/testfile5.txt",
    ]

    (tmp_path / ".prefectignore").write_text("testdir1/*\n.prefectignore\n")

    for file in files:
        filepath = tmp_path / file
        filepath.parent.mkdir(parents=True, exist_ok=True)
        filepath.write_text("Sample text")

    return tmp_path


@pytest.fixture
def dummy_service_account_info():
    info = {
        "type": "service_account",
        "project_id": "dummy_project_id",
        "private_key_id": "dummy_private_key_id",
        "private_key": "dummy_private_key",
        "client_email": "dummy_client_email",
        "client_id": "dummy_client_id",
        "auth_uri": "dummy_auth_uri",
        "token_uri": "dummy_token_uri",
        "auth_provider_x509_cert_url": "dummy_auth_provider_x509_cert_url",
        "client_x509_cert_url": "dummy_client_x509_cert_url",
    }
    return info


@pytest.fixture
def dummy_service_account_file(tmp_path):
    info = {
        "type": "service_account",
        "project_id": "dummy_project_id",
        "private_key_id": "dummy_private_key_id",
        "private_key": "dummy_private_key",
        "client_email": "dummy_client_email",
        "client_id": "dummy_client_id",
        "auth_uri": "dummy_auth_uri",
        "token_uri": "dummy_token_uri",
        "auth_provider_x509_cert_url": "dummy_auth_provider_x509_cert_url",
        "client_x509_cert_url": "dummy_client_x509_cert_url",
    }
    file = tmp_path / "dummy_service_account_file.json"
    file.write_text(json.dumps(info))
    return str(file)


def test_push_to_gcs(gcs_setup, tmp_files, mock_credentials):
    mocked_storage_client, mocked_bucket, mocked_blob = gcs_setup

    bucket_name = "my-test-bucket"
    folder = "my-project"

    os.chdir(tmp_files)

    push_to_gcs(bucket_name, folder)

    # Assert that the StorageClient methods are called with the correct arguments
    mocked_storage_client.bucket.assert_called_with(bucket_name)
    assert mocked_bucket.blob.call_count == 4
    assert mocked_blob.upload_from_filename.call_count == 4
    uploaded_files = [
        args[0][0].name for args in mocked_blob.upload_from_filename.call_args_list
    ]
    assert set(uploaded_files) == {
        "testfile1.txt",
        "testfile2.txt",
        "testfile3.txt",
        "testfile5.txt",
    }


@pytest.mark.parametrize(
    "cleanup_options", [{}, {"delete_stale_files": False}, {"delete_stale_files": True}]
)
def test_push_to_gcs_stale_files(gcs_setup, tmp_files, monkeypatch, cleanup_options):
    storage_client, mocked_bucket, _ = gcs_setup
    bucket = "my-test-bucket"
    folder = "deployments/my-project"
    stale_keys = {f"{folder}/old.py", f"{folder}/testdir1/testfile4.txt"}
    preserved_keys = {
        f"{folder}-other/old.py",
        folder,
        f"{folder}/empty-dir/",
        f"{folder}/testfile1.txt",
        f"{folder}/testdir2/testfile5.txt",
    }
    blobs = {key: MagicMock() for key in stale_keys | preserved_keys}
    for key, blob in blobs.items():
        blob.name = key
    storage_client.list_blobs.side_effect = lambda bucket, prefix: (
        blob for key, blob in blobs.items() if key.startswith(prefix)
    )
    monkeypatch.chdir(tmp_files)

    result = push_to_gcs(bucket, f"{folder}/", **cleanup_options)

    assert result == {"bucket": bucket, "folder": f"{folder}/"}
    assert {call.args[0] for call in mocked_bucket.blob.call_args_list} == {
        f"{folder}/testfile1.txt",
        f"{folder}/testfile2.txt",
        f"{folder}/testfile3.txt",
        f"{folder}/testdir2/testfile5.txt",
    }
    if cleanup_options.get("delete_stale_files"):
        storage_client.list_blobs.assert_called_once_with(bucket, prefix=f"{folder}/")
        for key in stale_keys:
            blobs[key].delete.assert_called_once_with()
    else:
        storage_client.list_blobs.assert_not_called()
        preserved_keys |= stale_keys
    for key in preserved_keys:
        blobs[key].delete.assert_not_called()


@pytest.mark.parametrize("delete_stale_files", ["false", "true", 0, 1, None])
def test_push_to_gcs_rejects_non_boolean_cleanup(
    gcs_setup, tmp_files, monkeypatch, delete_stale_files
):
    storage_client, _, upload_blob = gcs_setup
    stale_blob = MagicMock()
    stale_blob.name = "deployment/old.py"
    storage_client.list_blobs.return_value = [stale_blob]
    monkeypatch.chdir(tmp_files)

    with pytest.raises(TypeError, match="delete_stale_files must be a boolean"):
        push_to_gcs("my-bucket", "deployment", delete_stale_files=delete_stale_files)

    upload_blob.upload_from_filename.assert_not_called()
    stale_blob.delete.assert_not_called()


def test_push_to_gcs_cleanup_empty_local_directory(gcs_setup, tmp_path, monkeypatch):
    storage_client, mocked_bucket, _ = gcs_setup
    stale_blob = MagicMock()
    stale_blob.name = "deployment/old.py"
    storage_client.list_blobs.side_effect = [[stale_blob], []]
    monkeypatch.chdir(tmp_path)

    push_to_gcs("my-bucket", "deployment", delete_stale_files=True)
    push_to_gcs("my-bucket", "deployment", delete_stale_files=True)

    stale_blob.delete.assert_called_once_with()
    mocked_bucket.blob.assert_not_called()


def test_push_to_gcs_cleanup_requires_folder():
    with pytest.raises(ValueError, match="requires a non-empty folder"):
        push_to_gcs("my-bucket", "", delete_stale_files=True)


def test_push_to_gcs_cleanup_skipped_on_upload_failure(
    gcs_setup, tmp_files, monkeypatch
):
    storage_client, _, mocked_blob = gcs_setup
    mocked_blob.upload_from_filename.side_effect = RuntimeError("upload failed")
    monkeypatch.chdir(tmp_files)

    with pytest.raises(RuntimeError, match="upload failed"):
        push_to_gcs("my-bucket", "deployment", delete_stale_files=True)

    storage_client.list_blobs.assert_not_called()


def test_pull_from_gcs(gcs_setup, tmp_path, mock_credentials):
    mocked_storage_client, mocked_bucket, mocked_blob = gcs_setup

    bucket_name = "my-test-bucket"
    folder = "my-project"

    files = {
        f"{folder}/testfile1.txt": "Hello, world!",
        f"{folder}/testfile2.txt": "Test content",
        f"{folder}/testdir1/testfile3.txt": "Nested file",
    }

    class MockBlob:
        def __init__(self, name):
            self.name = name

        def download_to_filename(self, local_blob_download_path):
            for key, content in files.items():
                if local_blob_download_path == PurePosixPath(
                    tmp_path
                    / relative_path_to_current_platform(key).relative_to(folder)
                ):
                    Path(local_blob_download_path).write_text(content)

    # Mock the list_blobs method to return the file names in the GCS bucket
    mocked_storage_client.list_blobs.return_value = [
        MockBlob(name=key) for key in files.keys()
    ]

    os.chdir(tmp_path)
    pull_from_gcs(bucket_name, folder)

    for key, content in files.items():
        target = Path(tmp_path) / PurePosixPath(key).relative_to(folder)
        assert target.exists()
        assert target.read_text() == content


def test_pull_from_gcs_ignores_sibling_prefix(gcs_setup, tmp_path, monkeypatch):
    mocked_storage_client, _, _ = gcs_setup

    def make_blob(name):
        blob = MagicMock()
        blob.name = name
        blob.download_to_filename.side_effect = lambda path: Path(path).write_text(name)
        return blob

    blobs = [make_blob("my-project/flow.py"), make_blob("my-project-old/flow.py")]
    mocked_storage_client.list_blobs.side_effect = lambda bucket, prefix: [
        blob for blob in blobs if blob.name.startswith(prefix)
    ]

    monkeypatch.chdir(tmp_path)
    pull_from_gcs("my-bucket", "my-project")

    assert (tmp_path / "flow.py").read_text() == "my-project/flow.py"
    blobs[1].download_to_filename.assert_not_called()


def test_pull_from_gcs_with_service_account_info(
    gcs_setup, tmp_path, dummy_service_account_info, mock_credentials
):
    mocked_storage_client, mocked_bucket, mocked_blob = gcs_setup

    bucket_name = "my-test-bucket"
    folder = "my-project"

    credentials = {
        "service_account_info": dummy_service_account_info,
    }

    os.chdir(tmp_path)
    pull_from_gcs(bucket_name, folder, credentials=credentials)

    mock_credentials.from_service_account_info.assert_called_once_with(
        dummy_service_account_info,
        scopes=["https://www.googleapis.com/auth/cloud-platform"],
    )


def test_pull_from_gcs_with_service_account_file(
    gcs_setup, tmp_path, dummy_service_account_file, mock_credentials
):
    mocked_storage_client, mocked_bucket, mocked_blob = gcs_setup

    bucket_name = "my-test-bucket"
    folder = "my-project"

    credentials = {
        "service_account_file": dummy_service_account_file,
    }

    os.chdir(tmp_path)
    pull_from_gcs(bucket_name, folder, credentials=credentials)

    mock_credentials.from_service_account_file.assert_called_once_with(
        dummy_service_account_file,
        scopes=["https://www.googleapis.com/auth/cloud-platform"],
    )


def test_push_to_gcs_with_service_account_info(
    gcs_setup, tmp_path, dummy_service_account_info, mock_credentials
):
    mocked_storage_client, mocked_bucket, mocked_blob = gcs_setup

    bucket_name = "my-test-bucket"
    folder = "my-project"

    credentials = {
        "service_account_info": dummy_service_account_info,
    }

    os.chdir(tmp_path)
    push_to_gcs(bucket_name, folder, credentials=credentials)

    mock_credentials.from_service_account_info.assert_called_once_with(
        dummy_service_account_info,
        scopes=["https://www.googleapis.com/auth/cloud-platform"],
    )


def test_push_to_gcs_with_service_account_file(
    gcs_setup, tmp_path, dummy_service_account_file, mock_credentials
):
    mocked_storage_client, mocked_bucket, mocked_blob = gcs_setup

    bucket_name = "my-test-bucket"
    folder = "my-project"

    credentials = {
        "service_account_file": dummy_service_account_file,
    }

    os.chdir(tmp_path)
    push_to_gcs(bucket_name, folder, credentials=credentials)

    mock_credentials.from_service_account_file.assert_called_once_with(
        dummy_service_account_file,
        scopes=["https://www.googleapis.com/auth/cloud-platform"],
    )
