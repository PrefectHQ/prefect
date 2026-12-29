import os
import stat
from io import BytesIO
from pathlib import Path, PurePosixPath
from unittest.mock import Mock

import pandas as pd
import pytest
from prefect_gcp.cloud_storage import (
    GcsBucket,
    cloud_storage_copy_blob,
    cloud_storage_create_bucket,
    cloud_storage_download_blob_as_bytes,
    cloud_storage_download_blob_to_file,
    cloud_storage_upload_blob_from_file,
    cloud_storage_upload_blob_from_string,
)

from prefect import flow


def test_cloud_storage_create_bucket(gcp_credentials):
    bucket = "expected"
    location = "US"

    @flow
    def test_flow():
        return cloud_storage_create_bucket(
            bucket, gcp_credentials, location=location, timeout=10
        )

    assert test_flow() == "expected"


@pytest.mark.parametrize("path", ["file.txt", Path("file.txt")])
def test_cloud_storage_download_blob_to_file(tmp_path, path, gcp_credentials):
    input_path = tmp_path / path
    if isinstance(path, str):
        input_path = str(input_path)

    @flow
    def test_flow():
        return cloud_storage_download_blob_to_file(
            "bucket", "blob", input_path, gcp_credentials, timeout=10
        )

    assert test_flow() == input_path
    assert Path(input_path).exists()


def test_cloud_storage_download_blob_as_bytes(gcp_credentials):
    @flow
    def test_flow():
        return cloud_storage_download_blob_as_bytes(
            "bucket", "blob", gcp_credentials, timeout=10
        )

    assert test_flow() == b"bytes"


@pytest.mark.parametrize(
    "file",
    [
        "./file_path.html",
        BytesIO(b"<div>bytes_data</div>"),
    ],
)
def test_cloud_storage_upload_blob_from_file(file, gcp_credentials):
    blob = "blob"
    content_type = "text/html"

    @flow
    def test_flow():
        return cloud_storage_upload_blob_from_file(
            file, "bucket", blob, gcp_credentials, content_type=content_type, timeout=10
        )

    assert test_flow() == blob


@pytest.mark.parametrize(
    "data",
    [
        "str_data",
        b"bytes_data",
    ],
)
@pytest.mark.parametrize("blob", [None, "blob"])
def test_cloud_storage_upload_blob_from_string(data, blob, gcp_credentials):
    blob = "blob"

    @flow
    def test_flow():
        return cloud_storage_upload_blob_from_string(
            data, "bucket", "blob", gcp_credentials, timeout=10
        )

    assert test_flow() == blob


@pytest.mark.parametrize("dest_blob", [None, "dest_blob"])
def test_cloud_storage_copy_blob(dest_blob, gcp_credentials):
    @flow
    def test_flow():
        return cloud_storage_copy_blob(
            "source_bucket",
            "dest_bucket",
            "source_blob",
            gcp_credentials,
            dest_blob=dest_blob,
            timeout=10,
        )

    if dest_blob is None:
        assert test_flow() == "source_blob"
    else:
        assert test_flow() == "dest_blob"


class TestGcsBucket:
    @pytest.fixture(params=["", "base_folder"])
    def gcs_bucket(self, gcp_credentials, request):
        return GcsBucket(
            bucket="bucket",
            gcp_credentials=gcp_credentials,
            bucket_folder=request.param,
        )

    def test_bucket_folder_suffix(self, gcs_bucket):
        bucket_folder = gcs_bucket.bucket_folder
        if bucket_folder:
            assert bucket_folder.endswith("/")
        else:
            assert bucket_folder == ""

    @pytest.mark.parametrize("path", ["", ".", "/", "subpath"])
    def test_resolve_path(self, gcs_bucket, path):
        actual = gcs_bucket._resolve_path(path)
        bucket_folder = gcs_bucket.bucket_folder
        expected = str(PurePosixPath(bucket_folder) / path)
        if expected in ["", "/", "."]:
            expected = None
        assert actual == expected

    def test_resolve_path_no_double_nesting(self, gcs_bucket):
        """
        Regression test for https://github.com/PrefectHQ/prefect/issues/20174

        When storage_block_id is null (e.g., context serialized to Ray workers),
        create_result_record() adds bucket_folder to storage_key via _resolve_path.
        Then write_path() calls _resolve_path again. Without the duplicate check,
        this causes double-nested paths like "results/results/abc123".
        """
        bucket_folder = gcs_bucket.bucket_folder
        if not bucket_folder:
            pytest.skip("Test only applies when bucket_folder is set")

        # Simulate path that already has bucket_folder prefix
        # (as would happen when create_result_record calls _resolve_path)
        already_prefixed_path = f"{bucket_folder}abc123"

        # When write_path calls _resolve_path again, it should NOT double-nest
        result = gcs_bucket._resolve_path(already_prefixed_path)

        # Should return the same path, not bucket_folder/bucket_folder/abc123
        assert result == already_prefixed_path
        assert not result.startswith(f"{bucket_folder}{bucket_folder}")

    def test_read_path(self, gcs_bucket):
        assert gcs_bucket.read_path("blob") == b"bytes"

    def test_write_path(self, gcs_bucket):
        bucket_folder = gcs_bucket.bucket_folder
        assert gcs_bucket.write_path("blob", b"bytes_data") == f"{bucket_folder}blob"

    @pytest.mark.parametrize("from_path", [None, "base_folder", "sub_folder"])
    @pytest.mark.parametrize("local_path", [None, "local_path"])
    def test_get_directory(self, gcs_bucket, tmp_path, from_path, local_path):
        os.chdir(tmp_path)

        actual = gcs_bucket.get_directory(from_path=from_path, local_path=local_path)

        prefix = os.path.join(gcs_bucket.bucket_folder, from_path or "")
        if local_path is None:
            local_path = os.path.abspath(".")
        else:
            local_path = os.path.abspath(os.path.expanduser(local_path))

        if from_path is None:
            from_path = gcs_bucket.bucket_folder

        # check all files exist on returned paths
        for file_path in actual:
            assert os.path.isfile(file_path)

        # check that returned file paths are correct
        if not prefix:
            expected = [
                os.path.join(local_path, "blob.txt"),
                os.path.join(local_path, "base_folder/nested_blob.txt"),
                os.path.join(local_path, "base_folder/sub_folder/nested_blob.txt"),
                os.path.join(local_path, "dotted.folder/nested_blob.txt"),
            ]
        elif prefix == "base_folder/sub_folder":
            # base_folder/sub_folder/nested_blob.txt
            expected = [
                os.path.join(local_path, "nested_blob.txt"),
            ]
        elif prefix == "base_folder" or prefix == "base_folder/":
            # base_folder/nested_blob.txt, base_folder/sub_folder/nested_blob.txt
            expected = [
                os.path.join(local_path, "nested_blob.txt"),
                os.path.join(local_path, "sub_folder/nested_blob.txt"),
            ]
        else:
            expected = []
        assert actual == expected

    def test_put_directory_skips_special_files(self, gcs_bucket, tmp_path, monkeypatch):
        (tmp_path / "data.txt").write_bytes(b"data")
        special = tmp_path / "local.sock"
        special.touch()
        original_stat = Path.stat

        def stat_entry(path, *args, **kwargs):
            if path == special:
                return Mock(st_mode=stat.S_IFSOCK)
            return original_stat(path, *args, **kwargs)

        monkeypatch.setattr(Path, "stat", stat_entry)
        assert gcs_bucket.put_directory(local_path=str(tmp_path)) == 1

    @pytest.mark.parametrize("to_path", [None, "to_path"])
    @pytest.mark.parametrize("ignore", [True, False])
    def test_put_directory(self, gcs_bucket, tmp_path, to_path, ignore):
        local_path = tmp_path / "a_directory"
        local_path.mkdir()

        (local_path / "abc.html").write_text("<div>abc</div>")
        (local_path / "cab.txt").write_text("cab")
        (local_path / "some_dir").mkdir()
        (local_path / "some_dir" / "nested_abc.html").write_text("<div>abc</div>")
        (local_path / "some_dir" / "nested_cab.txt").write_text("cab")

        expected = 4
        if ignore:
            ignore_file = tmp_path / "ignore.txt"
            ignore_file.write_text("*.html")
            expected -= 2
        else:
            ignore_file = None

        actual = gcs_bucket.put_directory(
            local_path=local_path, to_path=to_path, ignore_file=ignore_file
        )
        assert actual == expected

    def test_get_bucket(self, gcs_bucket):
        bucket = gcs_bucket.get_bucket()
        assert bucket.name == "my-bucket"

    def test_create_bucket(self, gcs_bucket):
        bucket = gcs_bucket.create_bucket(location="us-east1")
        assert bucket.name == "my-bucket"
        assert bucket.location == "us-east1"

    @pytest.fixture
    def gcs_bucket_no_bucket_folder(self, gcp_credentials):
        return GcsBucket(
            bucket="bucket",
            gcp_credentials=gcp_credentials,
        )

    @pytest.fixture(params=["base_folder", "base_folder/"])
    def gcs_bucket_with_bucket_folder(self, gcp_credentials, request):
        return GcsBucket(
            bucket="bucket",
            gcp_credentials=gcp_credentials,
            bucket_folder=request.param,
        )

    @pytest.fixture
    def pandas_dataframe(self):
        return pd.DataFrame.from_dict(
            {
                "name": ["John Doe", "Jane Doe", "Johny", "Jane"],
                "username": ["john.doe", "jane.doe", "johny", "jane"],
            }
        )

    def test_list_folders_root_folder(self, gcs_bucket_no_bucket_folder):
        folders = gcs_bucket_no_bucket_folder.list_folders()
        assert len(folders) == 3
        assert set(folders) == {
            "base_folder",
            "base_folder/sub_folder",
            "dotted.folder",
        }

    def test_list_folders_with_root_only(self, gcs_bucket_with_bucket_folder):
        folders = gcs_bucket_with_bucket_folder.list_folders()
        assert len(folders) == 2
        assert set(folders) == {"base_folder", "base_folder/sub_folder"}

    def test_list_folders_with_sub_folders(self, gcs_bucket_with_bucket_folder):
        folders = gcs_bucket_with_bucket_folder.list_folders("sub_folder/")
        assert len(folders) == 1
        assert folders[0] == "base_folder/sub_folder"

    def test_list_folders_with_dotted_folders(self, gcs_bucket_no_bucket_folder):
        folders = gcs_bucket_no_bucket_folder.list_folders("dotted.folder/")
        assert len(folders) == 1
        assert folders[0] == "dotted.folder"

    def test_list_blobs(self, gcs_bucket_no_bucket_folder):
        blobs = gcs_bucket_no_bucket_folder.list_blobs(folder="base_folder/")
        assert len(blobs) == 2
        assert blobs[0].name == "base_folder/nested_blob.txt"
        assert blobs[1].name == "base_folder/sub_folder/nested_blob.txt"

    def test_list_blobs_with_bucket_folder(self, gcs_bucket_with_bucket_folder):
        # test without setting folder
        blobs = gcs_bucket_with_bucket_folder.list_blobs()
        assert len(blobs) == 2
        assert blobs[0].name == "base_folder/nested_blob.txt"
        assert blobs[1].name == "base_folder/sub_folder/nested_blob.txt"

        # now test with sub_folder
        blobs = gcs_bucket_with_bucket_folder.list_blobs(folder="sub_folder")
        assert len(blobs) == 1
        assert blobs[0].name == "base_folder/sub_folder/nested_blob.txt"

    def test_list_blobs_root_folder(self, gcs_bucket_no_bucket_folder):
        blobs = gcs_bucket_no_bucket_folder.list_blobs(folder="")
        assert len(blobs) == 4
        assert blobs[0].name == "blob.txt"
        assert blobs[1].name == "base_folder/nested_blob.txt"
        assert blobs[2].name == "base_folder/sub_folder/nested_blob.txt"
        assert blobs[3].name == "dotted.folder/nested_blob.txt"

    def test_download_object_to_path_default(
        self, gcs_bucket_with_bucket_folder, tmp_path
    ):
        os.chdir(tmp_path)
        from_path = tmp_path / "from_path"
        output_to_path = gcs_bucket_with_bucket_folder.download_object_to_path(
            from_path
        )
        assert isinstance(output_to_path, Path)
        assert output_to_path == tmp_path / "from_path"
        assert output_to_path.read_text() == "abcdef"

    @pytest.mark.parametrize("type_", [str, Path])
    def test_download_object_to_path_set_to_path(
        self, gcs_bucket_with_bucket_folder, tmp_path, type_
    ):
        from_path = tmp_path / "from_path"
        to_path = type_(tmp_path / "to_path")
        output_to_path = gcs_bucket_with_bucket_folder.download_object_to_path(
            from_path, to_path
        )
        assert isinstance(to_path, type_)
        assert output_to_path == Path(to_path)
        assert output_to_path.read_text() == "abcdef"

    def test_download_object_to_file_object_bytesio(
        self, gcs_bucket_with_bucket_folder, tmp_path
    ):
        from_path = tmp_path / "from_path"
        with BytesIO() as buf:
            to_file_object = (
                gcs_bucket_with_bucket_folder.download_object_to_file_object(
                    from_path, buf
                )
            )
            assert to_file_object.getvalue() == b"abcdef"

    def test_download_object_to_file_object_bufferedwriter(
        self, gcs_bucket_with_bucket_folder, tmp_path
    ):
        from_path = tmp_path / "from_path"
        to_path = tmp_path / "to_path"
        with open(to_path, "wb") as f:
            gcs_bucket_with_bucket_folder.download_object_to_file_object(from_path, f)
        assert to_path.read_text() == "abcdef"

    def test_download_folder_to_path_default_no_bucket_folder(
        self, gcs_bucket_no_bucket_folder, tmp_path
    ):
        os.chdir(tmp_path)
        from_path = "base_folder"
        output_to_path = gcs_bucket_no_bucket_folder.download_folder_to_path(from_path)
        assert output_to_path == tmp_path
        assert (output_to_path / "nested_blob.txt").read_text() == "abcdef"
        assert (
            output_to_path / "sub_folder" / "nested_blob.txt"
        ).read_text() == "abcdef"

    def test_download_folder_to_path_default_with_bucket_folder(
        self, gcs_bucket_with_bucket_folder, tmp_path
    ):
        os.chdir(tmp_path)
        from_path = ""
        output_to_path = gcs_bucket_with_bucket_folder.download_folder_to_path(
            from_path
        )
        assert output_to_path == tmp_path
        assert (output_to_path / "nested_blob.txt").read_text() == "abcdef"
        assert (
            output_to_path / "sub_folder" / "nested_blob.txt"
        ).read_text() == "abcdef"

    def test_download_folder_to_path_no_bucket_folder(
        self, gcs_bucket_no_bucket_folder, tmp_path
    ):
        from_path = "base_folder"
        to_path = tmp_path / "to_path"
        output_to_path = gcs_bucket_no_bucket_folder.download_folder_to_path(
            from_path, to_path
        )
        assert output_to_path == to_path
        assert (to_path / "nested_blob.txt").read_text() == "abcdef"
        assert (to_path / "sub_folder" / "nested_blob.txt").read_text() == "abcdef"

    def test_download_folder_to_path_nested(
        self, gcs_bucket_no_bucket_folder, tmp_path
    ):
        from_path = "base_folder/sub_folder"
        to_path = tmp_path / "to_path"
        output_to_path = gcs_bucket_no_bucket_folder.download_folder_to_path(
            from_path, to_path
        )
        assert output_to_path == to_path
        assert (to_path / "nested_blob.txt").read_text() == "abcdef"

    def test_download_folder_to_path_nested_with_bucket_folder(
        self, gcs_bucket_with_bucket_folder, tmp_path
    ):
        from_path = "sub_folder"
        to_path = tmp_path / "to_path"
        output_to_path = gcs_bucket_with_bucket_folder.download_folder_to_path(
            from_path, to_path
        )
        assert output_to_path == to_path
        assert (to_path / "nested_blob.txt").read_text() == "abcdef"

    def test_upload_from_path_default_with_bucket_folder(
        self, gcs_bucket_with_bucket_folder, tmp_path
    ):
        from_path = tmp_path / "from_path"
        from_path.write_text("abcdef")
        output_to_path = gcs_bucket_with_bucket_folder.upload_from_path(from_path)
        assert output_to_path == f"base_folder/{from_path.name}"

    def test_upload_from_path_set_with_bucket_folder(
        self, gcs_bucket_with_bucket_folder, tmp_path
    ):
        from_path = tmp_path / "from_path"
        from_path.write_text("abcdef")
        to_path = "to_path"
        output_to_path = gcs_bucket_with_bucket_folder.upload_from_path(
            from_path, to_path
        )
        assert output_to_path == f"base_folder/{to_path}"

    def test_upload_from_file_object_bytesio_with_bucket_folder(
        self, gcs_bucket_with_bucket_folder
    ):
        to_path = "to_path"
        with BytesIO() as buf:
            output_to_path = gcs_bucket_with_bucket_folder.upload_from_file_object(
                buf, to_path
            )
        assert output_to_path == f"base_folder/{to_path}"

    def test_upload_from_file_object_bufferedwriter_with_bucket_folder(
        self, gcs_bucket_with_bucket_folder, tmp_path
    ):
        to_path = "to_path"
        from_path = tmp_path / "from_path"
        with open(from_path, "wb") as f:
            output_to_path = gcs_bucket_with_bucket_folder.upload_from_file_object(
                f, to_path
            )
        assert output_to_path == f"base_folder/{to_path}"

    def test_upload_from_folder_default_no_bucket_folder(
        self, gcs_bucket_no_bucket_folder, tmp_path
    ):
        from_path = tmp_path / "from_path"
        from_path.mkdir()
        (from_path / "abc.html").write_text("<div>abc</div>")
        (from_path / "cab.txt").write_text("cab")
        (from_path / "some_dir").mkdir()

        output_to_path = gcs_bucket_no_bucket_folder.upload_from_folder(from_path)
        assert output_to_path == ""

    def test_upload_from_folder_default_with_bucket_folder(
        self, gcs_bucket_with_bucket_folder, tmp_path
    ):
        from_path = tmp_path / "from_path"
        from_path.mkdir()
        (from_path / "abc.html").write_text("<div>abc</div>")
        (from_path / "cab.txt").write_text("cab")
        (from_path / "some_dir").mkdir()

        output_to_path = gcs_bucket_with_bucket_folder.upload_from_folder(from_path)
        assert output_to_path == "base_folder"

    def test_upload_from_folder_set_to_path_no_bucket_folder(
        self, gcs_bucket_no_bucket_folder, tmp_path
    ):
        from_path = tmp_path / "from_path"
        from_path.mkdir()
        (from_path / "abc.html").write_text("<div>abc</div>")
        (from_path / "cab.txt").write_text("cab")
        (from_path / "some_dir").mkdir()

        output_to_path = gcs_bucket_no_bucket_folder.upload_from_folder(
            from_path, "to_path"
        )
        print(output_to_path)
        assert output_to_path == "to_path"

    def test_upload_from_folder_set_to_path_with_bucket_folder(
        self, gcs_bucket_with_bucket_folder, tmp_path
    ):
        from_path = tmp_path / "from_path"
        from_path.mkdir()
        (from_path / "abc.html").write_text("<div>abc</div>")
        (from_path / "cab.txt").write_text("cab")
        (from_path / "some_dir").mkdir()

        output_to_path = gcs_bucket_with_bucket_folder.upload_from_folder(
            from_path, "to_path"
        )
        assert output_to_path == "base_folder/to_path"

    def test_upload_from_dataframe_with_default_options(
        self, gcs_bucket_with_bucket_folder, pandas_dataframe
    ):
        to_path = "to_path"
        output_to_path = gcs_bucket_with_bucket_folder.upload_from_dataframe(
            df=pandas_dataframe, to_path=to_path
        )
        assert output_to_path == "base_folder/to_path.csv.gz"

    def test_upload_from_dataframe_with_parquet_output(
        self, gcs_bucket_with_bucket_folder, pandas_dataframe
    ):
        to_path = "to_path"
        output_to_path = gcs_bucket_with_bucket_folder.upload_from_dataframe(
            df=pandas_dataframe, to_path=to_path, serialization_format="parquet"
        )
        assert output_to_path == "base_folder/to_path.parquet"

    def test_upload_from_dataframe_with_parquet_snappy_output(
        self, gcs_bucket_with_bucket_folder, pandas_dataframe
    ):
        to_path = "to_path"
        output_to_path = gcs_bucket_with_bucket_folder.upload_from_dataframe(
            df=pandas_dataframe,
            to_path=to_path,
            serialization_format="parquet_snappy",
        )
        assert output_to_path == "base_folder/to_path.snappy.parquet"

    def test_upload_from_dataframe_with_parquet_gzip_output(
        self, gcs_bucket_with_bucket_folder, pandas_dataframe
    ):
        to_path = "to_path"
        output_to_path = gcs_bucket_with_bucket_folder.upload_from_dataframe(
            df=pandas_dataframe,
            to_path=to_path,
            serialization_format="parquet_gzip",
        )
        assert output_to_path == "base_folder/to_path.gz.parquet"

    def test_upload_from_dataframe_with_csv_output(
        self, gcs_bucket_with_bucket_folder, pandas_dataframe
    ):
        to_path = "to_path"
        output_to_path = gcs_bucket_with_bucket_folder.upload_from_dataframe(
            df=pandas_dataframe, to_path=to_path, serialization_format="csv"
        )
        assert output_to_path == "base_folder/to_path.csv"

    def test_upload_from_dataframe_with_csv_gzip_output(
        self, gcs_bucket_with_bucket_folder, pandas_dataframe
    ):
        to_path = "to_path"
        output_to_path = gcs_bucket_with_bucket_folder.upload_from_dataframe(
            df=pandas_dataframe, to_path=to_path, serialization_format="csv_gzip"
        )
        assert output_to_path == "base_folder/to_path.csv.gz"

    def test_upload_from_dataframe_with_invalid_serialization_should_raise_key_error(
        self, gcs_bucket_with_bucket_folder, pandas_dataframe
    ):
        with pytest.raises(KeyError):
            to_path = "to_path"
            gcs_bucket_with_bucket_folder.upload_from_dataframe(
                df=pandas_dataframe, to_path=to_path, serialization_format="pickle"
            )

    def test_bucket_folder_path_no_duplication(self, gcp_credentials):
        """
        Regression test for issue #18227: Setting a bucket folder on GCS Bucket block breaks task caching

        The bug was that cache files were being written to alpha/alpha/xxx instead of alpha/xxx
        due to bucket folder being applied twice in the path resolution chain.
        """
        from io import BytesIO

        # Create a GCS bucket with bucket_folder set (like in the issue)
        gcs_bucket = GcsBucket(
            bucket="test-bucket", gcp_credentials=gcp_credentials, bucket_folder="alpha"
        )

        # Test that write_path doesn't duplicate the bucket folder
        # This simulates what happens when Prefect writes cache/result files
        cache_key = "761db2ef8cf25ad06b5203ca47f4f20d"
        result_path = gcs_bucket.write_path(cache_key, b"cache_data")

        # Should be "alpha/761db2ef8cf25ad06b5203ca47f4f20d", NOT "alpha/alpha/761db2ef8cf25ad06b5203ca47f4f20d"
        assert result_path == f"alpha/{cache_key}"
        assert not result_path.startswith("alpha/alpha/")

        # Test that reading from the same path works (path consistency)
        read_data = gcs_bucket.read_path(cache_key)
        assert read_data == b"bytes"

        # Test other public methods that use path resolution
        # These should also not duplicate the bucket folder
        upload_path = gcs_bucket.upload_from_file_object(
            from_file_object=BytesIO(b"test_data"), to_path=cache_key
        )
        assert upload_path == f"alpha/{cache_key}"

    def test_bucket_folder_path_already_prefixed_no_duplication(self, gcp_credentials):
        """
        Test that paths already containing the bucket folder prefix don't get duplicated.

        This tests the specific condition that was causing the duplication bug.
        """
        from io import BytesIO

        gcs_bucket = GcsBucket(
            bucket="test-bucket", gcp_credentials=gcp_credentials, bucket_folder="alpha"
        )

        # Test upload methods with already-prefixed paths
        already_prefixed_path = "alpha/some_file.txt"

        upload_path = gcs_bucket.upload_from_file_object(
            from_file_object=BytesIO(b"test_data"), to_path=already_prefixed_path
        )
        assert upload_path == "alpha/some_file.txt"


class TestGcsBucketFolderPrefixBoundary:
    """Regression tests for sibling-prefix isolation in GcsBucket folder downloads."""

    @staticmethod
    def _make_fake_client():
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

        class FakeBlob:
            def __init__(self, name: str):
                self.name = name

            def download_to_filename(self, filename, **kwargs):
                Path(filename).write_bytes(objects[self.name])

            def download_to_file(self, file_obj, **kwargs):
                file_obj.write(objects[self.name])

        class FakeBucket:
            def blob(self, name: str, **kwargs):
                return FakeBlob(name)

            def get_blob(self, name: str, **kwargs):
                return FakeBlob(name)

        class FakeClient:
            def list_blobs(self, bucket, prefix=None):
                seen_prefixes.append(prefix)
                return [
                    FakeBlob(name)
                    for name in objects
                    if not prefix or name.startswith(prefix)
                ]

            def bucket(self, bucket):
                return FakeBucket()

            def get_bucket(self, bucket):
                return FakeBucket()

        return FakeClient(), seen_prefixes

    @pytest.mark.parametrize(
        ("bucket_folder", "from_path"),
        [
            ("", "flows"),
            ("", "flows/"),
            ("flows", None),
        ],
    )
    def test_get_directory_excludes_siblings(
        self, gcp_credentials, tmp_path, monkeypatch, bucket_folder, from_path
    ):
        client, seen_prefixes = self._make_fake_client()
        monkeypatch.setattr(
            gcp_credentials, "get_cloud_storage_client", lambda **kwargs: client
        )
        target = tmp_path / "target"
        target.mkdir()

        gcs_bucket = GcsBucket(
            bucket="test-bucket",
            gcp_credentials=gcp_credentials,
            bucket_folder=bucket_folder,
        )
        gcs_bucket.get_directory(from_path=from_path, local_path=str(target))

        written = sorted(
            str(p.relative_to(tmp_path)) for p in tmp_path.rglob("*") if p.is_file()
        )
        assert seen_prefixes == ["flows/"]
        assert written == ["target/flow.py", "target/sub/flow.py"]

    @pytest.mark.parametrize(
        ("bucket_folder", "from_path"),
        [
            ("", "flows"),
            ("", "flows/"),
            ("flows", None),
        ],
    )
    async def test_aget_directory_excludes_siblings(
        self, gcp_credentials, tmp_path, monkeypatch, bucket_folder, from_path
    ):
        client, seen_prefixes = self._make_fake_client()
        monkeypatch.setattr(
            gcp_credentials, "get_cloud_storage_client", lambda **kwargs: client
        )
        target = tmp_path / "target"
        target.mkdir()

        gcs_bucket = GcsBucket(
            bucket="test-bucket",
            gcp_credentials=gcp_credentials,
            bucket_folder=bucket_folder,
        )
        await gcs_bucket.aget_directory(from_path=from_path, local_path=str(target))

        written = sorted(
            str(p.relative_to(tmp_path)) for p in tmp_path.rglob("*") if p.is_file()
        )
        assert seen_prefixes == ["flows/"]
        assert written == ["target/flow.py", "target/sub/flow.py"]

    @pytest.mark.parametrize(
        ("bucket_folder", "from_folder"),
        [
            ("", "flows"),
            ("", "flows/"),
            ("flows", ""),
        ],
    )
    def test_download_folder_to_path_excludes_siblings(
        self, gcp_credentials, tmp_path, monkeypatch, bucket_folder, from_folder
    ):
        client, seen_prefixes = self._make_fake_client()
        monkeypatch.setattr(
            gcp_credentials, "get_cloud_storage_client", lambda **kwargs: client
        )
        target = tmp_path / "target"
        target.mkdir()

        gcs_bucket = GcsBucket(
            bucket="test-bucket",
            gcp_credentials=gcp_credentials,
            bucket_folder=bucket_folder,
        )
        gcs_bucket.download_folder_to_path(from_folder, target)

        written = sorted(
            str(p.relative_to(tmp_path)) for p in tmp_path.rglob("*") if p.is_file()
        )
        assert seen_prefixes == ["flows/"]
        assert written == ["target/flow.py", "target/sub/flow.py"]

    @pytest.mark.parametrize(
        ("bucket_folder", "from_folder"),
        [
            ("", "flows"),
            ("", "flows/"),
            ("flows", ""),
        ],
    )
    async def test_adownload_folder_to_path_excludes_siblings(
        self, gcp_credentials, tmp_path, monkeypatch, bucket_folder, from_folder
    ):
        client, seen_prefixes = self._make_fake_client()
        monkeypatch.setattr(
            gcp_credentials, "get_cloud_storage_client", lambda **kwargs: client
        )
        target = tmp_path / "target"
        target.mkdir()

        gcs_bucket = GcsBucket(
            bucket="test-bucket",
            gcp_credentials=gcp_credentials,
            bucket_folder=bucket_folder,
        )
        await gcs_bucket.adownload_folder_to_path(from_folder, target)

        written = sorted(
            str(p.relative_to(tmp_path)) for p in tmp_path.rglob("*") if p.is_file()
        )
        assert seen_prefixes == ["flows/"]
        assert written == ["target/flow.py", "target/sub/flow.py"]

    @pytest.mark.parametrize("from_path", [None, "", ".", "/"])
    def test_get_directory_bucket_root(
        self, gcp_credentials, tmp_path, monkeypatch, from_path
    ):
        client, seen_prefixes = self._make_fake_client()
        monkeypatch.setattr(
            gcp_credentials, "get_cloud_storage_client", lambda **kwargs: client
        )
        target = tmp_path / "target"
        target.mkdir()

        gcs_bucket = GcsBucket(bucket="test-bucket", gcp_credentials=gcp_credentials)
        gcs_bucket.get_directory(from_path=from_path, local_path=str(target))

        written = sorted(
            str(p.relative_to(target)) for p in target.rglob("*") if p.is_file()
        )
        assert seen_prefixes == [None]
        assert written == [
            "flows-old/flow.py",
            "flows.py",
            "flows/flow.py",
            "flows/sub/flow.py",
            "leading/file.py",
            "root.py",
        ]

    def test_download_folder_to_path_bucket_root(
        self, gcp_credentials, tmp_path, monkeypatch
    ):
        client, seen_prefixes = self._make_fake_client()
        monkeypatch.setattr(
            gcp_credentials, "get_cloud_storage_client", lambda **kwargs: client
        )
        target = tmp_path / "target"
        target.mkdir()

        gcs_bucket = GcsBucket(bucket="test-bucket", gcp_credentials=gcp_credentials)
        gcs_bucket.download_folder_to_path("", target)

        written = sorted(
            str(p.relative_to(target)) for p in target.rglob("*") if p.is_file()
        )
        assert seen_prefixes == [None]
        assert written == [
            "flows-old/flow.py",
            "flows.py",
            "flows/flow.py",
            "flows/sub/flow.py",
            "leading/file.py",
            "root.py",
        ]

    def test_list_blobs_preserves_raw_prefix(self, gcp_credentials, monkeypatch):
        client, seen_prefixes = self._make_fake_client()
        monkeypatch.setattr(
            gcp_credentials, "get_cloud_storage_client", lambda **kwargs: client
        )

        gcs_bucket = GcsBucket(bucket="test-bucket", gcp_credentials=gcp_credentials)
        blobs = gcs_bucket.list_blobs("flows")

        assert seen_prefixes == ["flows"]
        assert sorted(blob.name for blob in blobs) == [
            "flows-old/flow.py",
            "flows.py",
            "flows/flow.py",
            "flows/sub/flow.py",
        ]

    def test_leading_slash_bucket_folder_preserved(
        self, gcp_credentials, tmp_path, monkeypatch
    ):
        objects = {
            "/flows/flow.py": b"leading-slash",
            "/flows-old/flow.py": b"leading-slash-sibling",
            "flows/flow.py": b"no-leading-slash",
        }
        seen_prefixes = []

        class FakeBlob:
            def __init__(self, name: str):
                self.name = name

            def download_to_filename(self, filename, **kwargs):
                Path(filename).write_bytes(objects[self.name])

            def download_to_file(self, file_obj, **kwargs):
                file_obj.write(objects[self.name])

        class FakeBucket:
            def blob(self, name: str, **kwargs):
                return FakeBlob(name)

            def get_blob(self, name: str, **kwargs):
                return FakeBlob(name)

        class FakeClient:
            def list_blobs(self, bucket, prefix=None):
                seen_prefixes.append(prefix)
                return [
                    FakeBlob(name)
                    for name in objects
                    if not prefix or name.startswith(prefix)
                ]

            def bucket(self, bucket):
                return FakeBucket()

            def get_bucket(self, bucket):
                return FakeBucket()

        monkeypatch.setattr(
            gcp_credentials, "get_cloud_storage_client", lambda **kwargs: FakeClient()
        )

        gcs_bucket = GcsBucket(
            bucket="test-bucket",
            gcp_credentials=gcp_credentials,
            bucket_folder="/flows/",
        )

        target_get = tmp_path / "target_get"
        target_get.mkdir()
        gcs_bucket.get_directory(local_path=str(target_get))
        assert (target_get / "flow.py").read_bytes() == b"leading-slash"
        assert sorted(
            str(p.relative_to(target_get)) for p in target_get.rglob("*") if p.is_file()
        ) == ["flow.py"]

        target_dl = tmp_path / "target_dl"
        target_dl.mkdir()
        gcs_bucket.download_folder_to_path("", target_dl)
        assert (target_dl / "flow.py").read_bytes() == b"leading-slash"
        assert sorted(
            str(p.relative_to(target_dl)) for p in target_dl.rglob("*") if p.is_file()
        ) == ["flow.py"]

        assert seen_prefixes == ["/flows/", "/flows/"]

    def test_slash_bucket_folder_preserved(
        self, gcp_credentials, tmp_path, monkeypatch
    ):
        objects = {
            "/flow.py": b"slash-prefixed",
            "flow.py": b"unprefixed",
        }
        seen_prefixes = []

        class FakeBlob:
            def __init__(self, name: str):
                self.name = name

            def download_to_filename(self, filename, **kwargs):
                Path(filename).write_bytes(objects[self.name])

            def download_to_file(self, file_obj, **kwargs):
                file_obj.write(objects[self.name])

        class FakeBucket:
            def blob(self, name: str, **kwargs):
                return FakeBlob(name)

            def get_blob(self, name: str, **kwargs):
                return FakeBlob(name)

        class FakeClient:
            def list_blobs(self, bucket, prefix=None):
                seen_prefixes.append(prefix)
                return [
                    FakeBlob(name)
                    for name in objects
                    if not prefix or name.startswith(prefix)
                ]

            def bucket(self, bucket):
                return FakeBucket()

            def get_bucket(self, bucket):
                return FakeBucket()

        monkeypatch.setattr(
            gcp_credentials, "get_cloud_storage_client", lambda **kwargs: FakeClient()
        )

        gcs_bucket = GcsBucket(
            bucket="test-bucket",
            gcp_credentials=gcp_credentials,
            bucket_folder="/",
        )

        for idx, from_arg in enumerate([None, "", ".", "/"]):
            target_get = tmp_path / f"target_get_{idx}"
            target_get.mkdir()
            gcs_bucket.get_directory(from_path=from_arg, local_path=str(target_get))
            assert (target_get / "flow.py").read_bytes() == b"slash-prefixed"
            assert sorted(
                str(p.relative_to(target_get))
                for p in target_get.rglob("*")
                if p.is_file()
            ) == ["flow.py"]

        for idx, from_arg in enumerate(["", ".", "/"]):
            target_dl = tmp_path / f"target_dl_{idx}"
            target_dl.mkdir()
            gcs_bucket.download_folder_to_path(from_arg, target_dl)
            assert (target_dl / "flow.py").read_bytes() == b"slash-prefixed"
            assert sorted(
                str(p.relative_to(target_dl))
                for p in target_dl.rglob("*")
                if p.is_file()
            ) == ["flow.py"]

        assert seen_prefixes == ["/"] * 7

    async def test_async_slash_bucket_folder_preserved(
        self, gcp_credentials, tmp_path, monkeypatch
    ):
        objects = {
            "/flow.py": b"slash-prefixed",
            "flow.py": b"unprefixed",
        }
        seen_prefixes = []

        class FakeBlob:
            def __init__(self, name: str):
                self.name = name

            def download_to_filename(self, filename, **kwargs):
                Path(filename).write_bytes(objects[self.name])

            def download_to_file(self, file_obj, **kwargs):
                file_obj.write(objects[self.name])

        class FakeBucket:
            def blob(self, name: str, **kwargs):
                return FakeBlob(name)

            def get_blob(self, name: str, **kwargs):
                return FakeBlob(name)

        class FakeClient:
            def list_blobs(self, bucket, prefix=None):
                seen_prefixes.append(prefix)
                return [
                    FakeBlob(name)
                    for name in objects
                    if not prefix or name.startswith(prefix)
                ]

            def bucket(self, bucket):
                return FakeBucket()

            def get_bucket(self, bucket):
                return FakeBucket()

        monkeypatch.setattr(
            gcp_credentials, "get_cloud_storage_client", lambda **kwargs: FakeClient()
        )

        gcs_bucket = GcsBucket(
            bucket="test-bucket",
            gcp_credentials=gcp_credentials,
            bucket_folder="/",
        )

        for idx, from_arg in enumerate([None, "", ".", "/"]):
            target_aget = tmp_path / f"target_aget_{idx}"
            target_aget.mkdir()
            await gcs_bucket.aget_directory(
                from_path=from_arg, local_path=str(target_aget)
            )
            assert (target_aget / "flow.py").read_bytes() == b"slash-prefixed"
            assert sorted(
                str(p.relative_to(target_aget))
                for p in target_aget.rglob("*")
                if p.is_file()
            ) == ["flow.py"]

        for idx, from_arg in enumerate(["", ".", "/"]):
            target_adl = tmp_path / f"target_adl_{idx}"
            target_adl.mkdir()
            await gcs_bucket.adownload_folder_to_path(from_arg, target_adl)
            assert (target_adl / "flow.py").read_bytes() == b"slash-prefixed"
            assert sorted(
                str(p.relative_to(target_adl))
                for p in target_adl.rglob("*")
                if p.is_file()
            ) == ["flow.py"]

        assert seen_prefixes == ["/"] * 7

    async def test_multiple_trailing_slashes_preserved(
        self, gcp_credentials, tmp_path, monkeypatch
    ):
        objects = {
            "flows//flow.py": b"double-slash",
            "flows/flow.py": b"single-slash",
        }
        seen_prefixes = []

        class FakeBlob:
            def __init__(self, name: str):
                self.name = name

            def download_to_filename(self, filename, **kwargs):
                Path(filename).write_bytes(objects[self.name])

            def download_to_file(self, file_obj, **kwargs):
                file_obj.write(objects[self.name])

        class FakeBucket:
            def blob(self, name: str, **kwargs):
                return FakeBlob(name)

            def get_blob(self, name: str, **kwargs):
                return FakeBlob(name)

        class FakeClient:
            def list_blobs(self, bucket, prefix=None):
                seen_prefixes.append(prefix)
                return [
                    FakeBlob(name)
                    for name in objects
                    if not prefix or name.startswith(prefix)
                ]

            def bucket(self, bucket):
                return FakeBucket()

            def get_bucket(self, bucket):
                return FakeBucket()

        monkeypatch.setattr(
            gcp_credentials, "get_cloud_storage_client", lambda **kwargs: FakeClient()
        )

        gcs_bucket = GcsBucket(
            bucket="test-bucket",
            gcp_credentials=gcp_credentials,
            bucket_folder="flows//",
        )

        target_aget = tmp_path / "target_aget"
        target_aget.mkdir()
        await gcs_bucket.aget_directory(local_path=str(target_aget))
        assert (target_aget / "flow.py").read_bytes() == b"double-slash"
        assert sorted(
            str(p.relative_to(target_aget))
            for p in target_aget.rglob("*")
            if p.is_file()
        ) == ["flow.py"]

        assert seen_prefixes == ["flows//"]

    async def test_dot_slash_bucket_folder_preserved(
        self, gcp_credentials, tmp_path, monkeypatch
    ):
        objects = {
            "./flow.py": b"dot-slash",
            "flow.py": b"unprefixed",
        }
        seen_prefixes = []

        class FakeBlob:
            def __init__(self, name: str):
                self.name = name

            def download_to_filename(self, filename, **kwargs):
                Path(filename).write_bytes(objects[self.name])

            def download_to_file(self, file_obj, **kwargs):
                file_obj.write(objects[self.name])

        class FakeBucket:
            def blob(self, name: str, **kwargs):
                return FakeBlob(name)

            def get_blob(self, name: str, **kwargs):
                return FakeBlob(name)

        class FakeClient:
            def list_blobs(self, bucket, prefix=None):
                seen_prefixes.append(prefix)
                return [
                    FakeBlob(name)
                    for name in objects
                    if not prefix or name.startswith(prefix)
                ]

            def bucket(self, bucket):
                return FakeBucket()

            def get_bucket(self, bucket):
                return FakeBucket()

        monkeypatch.setattr(
            gcp_credentials, "get_cloud_storage_client", lambda **kwargs: FakeClient()
        )

        gcs_bucket = GcsBucket(
            bucket="test-bucket",
            gcp_credentials=gcp_credentials,
            bucket_folder="./",
        )

        target_aget = tmp_path / "target_aget"
        target_aget.mkdir()
        await gcs_bucket.aget_directory(local_path=str(target_aget))
        assert (target_aget / "flow.py").read_bytes() == b"dot-slash"
        assert sorted(
            str(p.relative_to(target_aget))
            for p in target_aget.rglob("*")
            if p.is_file()
        ) == ["flow.py"]

        assert seen_prefixes == ["./"]

    async def test_root_download_collision_raises(
        self, gcp_credentials, tmp_path, monkeypatch
    ):
        objects = {
            "/flow.py": b"slash-prefixed",
            "flow.py": b"unprefixed",
        }

        class FakeBlob:
            def __init__(self, name: str):
                self.name = name

            def download_to_filename(self, filename, **kwargs):
                Path(filename).write_bytes(objects[self.name])

            def download_to_file(self, file_obj, **kwargs):
                file_obj.write(objects[self.name])

        class FakeBucket:
            def blob(self, name: str, **kwargs):
                return FakeBlob(name)

            def get_blob(self, name: str, **kwargs):
                return FakeBlob(name)

        class FakeClient:
            def list_blobs(self, bucket, prefix=None):
                return [
                    FakeBlob(name)
                    for name in objects
                    if not prefix or name.startswith(prefix)
                ]

            def bucket(self, bucket):
                return FakeBucket()

            def get_bucket(self, bucket):
                return FakeBucket()

        monkeypatch.setattr(
            gcp_credentials, "get_cloud_storage_client", lambda **kwargs: FakeClient()
        )

        gcs_bucket = GcsBucket(bucket="test-bucket", gcp_credentials=gcp_credentials)

        target_aget = tmp_path / "target_aget"
        target_aget.mkdir()
        with pytest.raises(ValueError, match="collides with blob"):
            await gcs_bucket.aget_directory(local_path=str(target_aget))
        assert list(target_aget.rglob("*")) == []

        target_adl = tmp_path / "target_adl"
        target_adl.mkdir()
        with pytest.raises(ValueError, match="collides with blob"):
            await gcs_bucket.adownload_folder_to_path("", target_adl)
        assert list(target_adl.rglob("*")) == []

    @pytest.mark.parametrize(
        ("bucket_folder", "expected_prefix"),
        [
            ("flows//", "flows/"),
            ("./flows/", "flows/"),
        ],
    )
    async def test_upload_download_round_trip_and_nested_folder(
        self, gcp_credentials, tmp_path, monkeypatch, bucket_folder, expected_prefix
    ):
        objects = {"flows-old/flow.py": b"sibling"}
        seen_prefixes = []

        class FakeBlob:
            def __init__(self, name: str):
                self.name = name

            def upload_from_filename(self, filename, **kwargs):
                objects[self.name] = Path(filename).read_bytes()

            def upload_from_string(self, data, **kwargs):
                objects[self.name] = (
                    data.encode() if isinstance(data, str) else bytes(data)
                )

            def download_to_filename(self, filename, **kwargs):
                Path(filename).write_bytes(objects[self.name])

            def download_to_file(self, file_obj, **kwargs):
                file_obj.write(objects[self.name])

            def download_as_bytes(self, **kwargs):
                return objects[self.name]

        class FakeBucket:
            def blob(self, name: str, **kwargs):
                return FakeBlob(name)

            def get_blob(self, name: str, **kwargs):
                return FakeBlob(name)

        class FakeClient:
            def list_blobs(self, bucket, prefix=None):
                seen_prefixes.append(prefix)
                return [
                    FakeBlob(name)
                    for name in objects
                    if not prefix or name.startswith(prefix)
                ]

            def bucket(self, bucket):
                return FakeBucket()

            def get_bucket(self, bucket):
                return FakeBucket()

        monkeypatch.setattr(
            gcp_credentials, "get_cloud_storage_client", lambda **kwargs: FakeClient()
        )

        src = tmp_path / "src"
        src.mkdir()
        (src / "flow.py").write_bytes(b"uploaded-flow")
        (src / "sub").mkdir()
        (src / "sub" / "flow.py").write_bytes(b"nested-flow")

        gcs_bucket = GcsBucket(
            bucket="test-bucket",
            gcp_credentials=gcp_credentials,
            bucket_folder=bucket_folder,
        )

        await gcs_bucket.aput_directory(local_path=str(src))
        assert f"{expected_prefix}flow.py" in objects
        assert f"{expected_prefix}sub/flow.py" in objects

        dst_dl = tmp_path / "dst_dl"
        dst_dl.mkdir()
        await gcs_bucket.adownload_folder_to_path("", dst_dl)
        assert (dst_dl / "flow.py").read_bytes() == b"uploaded-flow"
        assert (dst_dl / "sub" / "flow.py").read_bytes() == b"nested-flow"
        assert not (dst_dl / "flows-old").exists()

        dst_sub_get = tmp_path / "dst_sub_get"
        dst_sub_get.mkdir()
        await gcs_bucket.aget_directory(from_path="sub", local_path=str(dst_sub_get))
        assert (dst_sub_get / "flow.py").read_bytes() == b"nested-flow"
        assert sorted(
            str(p.relative_to(dst_sub_get))
            for p in dst_sub_get.rglob("*")
            if p.is_file()
        ) == ["flow.py"]

        dst_sub_dl = tmp_path / "dst_sub_dl"
        dst_sub_dl.mkdir()
        await gcs_bucket.adownload_folder_to_path("sub", dst_sub_dl)
        assert (dst_sub_dl / "flow.py").read_bytes() == b"nested-flow"

        await gcs_bucket.awrite_path("result.json", b'{"ok": true}')
        assert f"{expected_prefix}result.json" in objects
        assert await gcs_bucket.aread_path("result.json") == b'{"ok": true}'

        assert seen_prefixes == [
            expected_prefix,
            f"{expected_prefix}sub/",
            f"{expected_prefix}sub/",
        ]
