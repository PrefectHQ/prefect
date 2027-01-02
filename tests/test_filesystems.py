import logging
import os
import shutil
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Tuple
from unittest.mock import MagicMock, patch

import pytest

import prefect
from prefect.filesystems import (
    SMB,
    LocalFileSystem,
    RemoteFileSystem,
)
from prefect.utilities.filesystem import tmpchdir

TEST_PROJECTS_DIR = prefect.__development_base_path__ / "tests" / "test-projects"


def setup_test_directory(tmp_src: str, sub_dir: str = "puppy") -> Tuple[str, str]:
    """Add files and directories to a temporary directory. Returns a tuple with the
    expected parent-level contents and the expected child-level contents.
    """
    # add file to tmp_src
    f1_name = "dog.text"
    f1_path = Path(tmp_src) / f1_name
    f1 = open(f1_path, "w")
    f1.close()

    # add sub-directory to tmp_src
    sub_dir_path = Path(tmp_src) / sub_dir
    os.mkdir(sub_dir_path)

    # add file to sub-directory
    f2_name = "cat.txt"
    f2_path = sub_dir_path / f2_name
    f2 = open(f2_path, "w")
    f2.close()

    parent_contents = {f1_name, sub_dir}
    child_contents = {f2_name}

    assert set(os.listdir(tmp_src)) == parent_contents
    assert set(os.listdir(sub_dir_path)) == child_contents

    return parent_contents, child_contents


@pytest.mark.parametrize("sync", [False, True])
@pytest.mark.parametrize("storage", ["local", "remote"])
async def test_put_directory_requires_ignore_path(
    tmp_path: Path, storage: str, sync: bool
):
    if storage == "local":
        fs = LocalFileSystem(basepath=str(tmp_path / "destination"))
    else:
        fs = RemoteFileSystem(basepath=f"memory://{tmp_path.name}")

    with patch("prefect.filesystems.open") as mock_open:
        with pytest.raises(TypeError):
            if sync:
                fs.put_directory(local_path=str(tmp_path), ignore_file=123, _sync=True)
            else:
                await fs.aput_directory(local_path=str(tmp_path), ignore_file=123)
        mock_open.assert_not_called()


@pytest.mark.parametrize("sync", [False, True])
@pytest.mark.parametrize("storage", ["local", "remote"])
async def test_nested_ignored_files(tmp_path: Path, storage: str, sync: bool):
    """Copy/upload nested files while honoring POSIX ignore patterns on every OS."""
    source = tmp_path / "source"
    nested = source / "a" / "b"
    nested.mkdir(parents=True)
    (nested / "keep.py").write_text("pass")
    (nested / "ignored.txt").write_text("ignored")
    ignore_file = source / ".prefectignore"
    ignore_file.write_text("*\n!a/b/keep.py\n")

    if storage == "local":
        destination = tmp_path / "destination"
        fs = LocalFileSystem(basepath=str(destination))
    else:
        fs = RemoteFileSystem(basepath=f"memory://{tmp_path.name}/{sync}")

    if sync:
        fs.put_directory(
            local_path=str(source), ignore_file=str(ignore_file), _sync=True
        )
    else:
        await fs.aput_directory(local_path=str(source), ignore_file=str(ignore_file))

    assert await fs.aread_path("a/b/keep.py") == b"pass"
    if storage == "local":
        assert not (destination / "a" / "b" / "ignored.txt").exists()
    else:
        with pytest.raises(FileNotFoundError):
            await fs.aread_path("a/b/ignored.txt")

    if storage == "local":
        # get_directory reads .prefectignore from its source automatically.
        downloaded = tmp_path / "downloaded"
        fs = LocalFileSystem(basepath=str(source))
        if sync:
            fs.get_directory(local_path=str(downloaded), _sync=True)
        else:
            await fs.aget_directory(local_path=str(downloaded))
        assert (downloaded / "a" / "b" / "keep.py").read_text() == "pass"
        assert not (downloaded / "a" / "b" / "ignored.txt").exists()


@pytest.mark.parametrize("sync", [False, True])
async def test_remote_put_directory_uploads_nothing_when_ignore_file_excludes_everything(
    tmp_path: Path, sync: bool
):
    source = tmp_path / "source"
    (source / "nested").mkdir(parents=True)
    (source / "demo.txt").write_text("demo")
    (source / "nested" / "config.txt").write_text("config")
    ignore_file = tmp_path / ".prefectignore"
    ignore_file.write_text("*\n")

    fs = RemoteFileSystem(basepath=f"memory://{tmp_path.name}/ignore-all-{sync}")

    if sync:
        count = fs.put_directory(
            local_path=str(source), ignore_file=str(ignore_file), _sync=True
        )
    else:
        count = await fs.aput_directory(
            local_path=str(source), ignore_file=str(ignore_file)
        )

    assert count == 0
    assert fs.filesystem.find(f"/{tmp_path.name}/ignore-all-{sync}") == []


class TestLocalFileSystem:
    def test_copy_accepts_another_spelling_of_same_directory(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ):
        source = tmp_path / "source"
        source.mkdir()
        (source / "notes").write_text("updated")
        destination = tmp_path / "Copy"
        destination.mkdir()
        alternate = tmp_path / "copy"
        if not alternate.exists():
            alternate.symlink_to(destination, target_is_directory=True)
        link = destination / "notes"
        link.symlink_to(alternate / "current")

        # Model a volume that preserves the spelling in the link target.
        resolve = Path.resolve

        def resolve_preserving_case(path: Path, strict: bool = False) -> Path:
            if path == link:
                return alternate / "current"
            return resolve(path, strict=strict)

        monkeypatch.setattr(Path, "resolve", resolve_preserving_case)
        fs = LocalFileSystem(basepath=str(source))
        fs.get_directory(local_path=str(destination))
        assert (destination / "current").read_text() == "updated"

    def test_copy_respects_volume_case_rules(self, tmp_path: Path):
        source = tmp_path / "source"
        source.mkdir()
        (source / "notes").write_text("updated")
        destination = tmp_path / "Copy"
        destination.mkdir()
        alternate = tmp_path / "copy"
        alternate.mkdir(exist_ok=True)
        (destination / "notes").symlink_to(alternate / "current")
        fs = LocalFileSystem(basepath=str(source))

        if alternate.samefile(destination):
            fs.get_directory(local_path=str(destination))
            assert (destination / "current").read_text() == "updated"
        else:
            with pytest.raises(ValueError, match="outside of the destination"):
                fs.get_directory(local_path=str(destination))
            assert not (alternate / "current").exists()

    def test_put_directory_honors_external_ignore_file_and_internal_links(
        self, tmp_path: Path
    ):
        source = tmp_path / "project"
        source.mkdir()
        (source / "notes").write_text("updated")
        (source / "draft").write_text("ignored")
        rules = tmp_path / "shared.ignore"
        rules.write_text("draft\n")
        destination = tmp_path / "copy"
        destination.mkdir()
        (destination / "notes").symlink_to("current")
        (destination / "draft").symlink_to(tmp_path / "other")

        fs = LocalFileSystem(basepath=str(destination))
        fs.put_directory(local_path=str(source), ignore_file=str(rules))

        assert (destination / "current").read_text() == "updated"
        assert not (tmp_path / "other").exists()

    @pytest.mark.parametrize("sync", [False, True])
    @pytest.mark.parametrize("direction", ["get", "put"])
    async def test_copy_checks_existing_destination_links(
        self, tmp_path: Path, direction: str, sync: bool
    ):
        source = tmp_path / "project"
        destination = tmp_path / "copy"
        (source / "data").mkdir(parents=True)
        destination.mkdir()
        (destination / "data").symlink_to(
            tmp_path / "archive", target_is_directory=True
        )
        if direction == "get":
            fs = LocalFileSystem(basepath=str(source))
            local_path = str(destination)
        else:
            fs = LocalFileSystem(basepath=str(destination))
            local_path = str(source)

        with pytest.raises(ValueError, match="outside of the destination"):
            if sync:
                getattr(fs, f"{direction}_directory")(local_path=local_path, _sync=True)
            else:
                await getattr(fs, f"a{direction}_directory")(local_path=local_path)

    @pytest.mark.parametrize("sync", [False, True])
    async def test_automatic_ignore_file_must_resolve_inside_block(
        self, tmp_path: Path, sync: bool
    ):
        source = tmp_path / "project"
        source.mkdir()
        (source / ".prefectignore").symlink_to(tmp_path / "shared.ignore")
        fs = LocalFileSystem(basepath=str(source))
        destination = str(tmp_path / "copy")

        with pytest.raises(ValueError, match="outside of the base path"):
            if sync:
                fs.get_directory(local_path=destination, _sync=True)
            else:
                await fs.aget_directory(local_path=destination)

    async def test_read_write_roundtrip(self, tmp_path):
        fs = LocalFileSystem(basepath=str(tmp_path))
        path = await fs.write_path("test.txt", content=b"hello")
        assert path.endswith("test.txt")
        assert await fs.read_path("test.txt") == b"hello"

    async def test_read_write_roundtrip_sync(self, tmp_path):
        fs = LocalFileSystem(basepath=str(tmp_path))
        path: str = await fs.write_path("test.txt", content=b"hello")
        assert path.endswith("test.txt")
        assert await fs.read_path("test.txt") == b"hello"

    async def test_write_with_missing_directory_creates(self, tmp_path):
        fs = LocalFileSystem(basepath=str(tmp_path))
        dst = Path("folder") / "test.txt"
        path = await fs.write_path(dst, content=b"hello")
        # as_posix because of windows delimiter
        assert Path(path).as_posix().endswith("folder/test.txt")
        assert (tmp_path / "folder").exists()
        assert (tmp_path / "folder" / "test.txt").read_text() == "hello"

    async def test_read_fails_for_directory(self, tmp_path):
        fs = LocalFileSystem(basepath=str(tmp_path))
        (tmp_path / "folder").mkdir()
        with pytest.raises(ValueError, match="not a file"):
            await fs.read_path(tmp_path / "folder")

    async def test_resolve_path(self, tmp_path):
        fs = LocalFileSystem(basepath=str(tmp_path))

        assert fs._resolve_path(tmp_path) == tmp_path
        assert fs._resolve_path(tmp_path / "subdirectory") == tmp_path / "subdirectory"
        assert fs._resolve_path("subdirectory") == tmp_path / "subdirectory"

    async def test_resolve_path_rejects_paths_outside_basepath(self, tmp_path):
        fs = LocalFileSystem(basepath=str(tmp_path / "sandbox"))
        (tmp_path / "sandbox").mkdir()

        with pytest.raises(ValueError, match="outside of the base path"):
            fs._resolve_path(tmp_path / "escape")

        with pytest.raises(ValueError, match="outside of the base path"):
            fs._resolve_path("../escape")

    @pytest.mark.parametrize(
        "method_name",
        ["read_path", "write_path", "get_directory", "put_directory"],
    )
    async def test_public_methods_reject_paths_outside_basepath(
        self, tmp_path, method_name
    ):
        basepath = tmp_path / "sandbox"
        basepath.mkdir()
        outside = tmp_path / "escape.txt"
        fs = LocalFileSystem(basepath=str(basepath))

        kwargs: dict[str, object]
        if method_name == "read_path":
            kwargs = {"path": str(outside)}
        elif method_name == "write_path":
            kwargs = {"path": str(outside), "content": b"nope"}
        elif method_name == "get_directory":
            kwargs = {"from_path": str(outside), "local_path": str(tmp_path / "dst")}
        else:
            kwargs = {"local_path": str(tmp_path), "to_path": str(outside)}

        with pytest.raises(ValueError, match="outside of the base path"):
            await getattr(fs, method_name)(**kwargs)

    async def test_get_directory_duplicate_directory(self, tmp_path):
        fs = LocalFileSystem(basepath=str(tmp_path))
        await fs.get_directory(".", ".")

    async def test_dir_contents_copied_correctly_with_get_directory(self, tmp_path):
        sub_dir_name = "puppy"

        parent_contents, child_contents = setup_test_directory(tmp_path, sub_dir_name)
        # move file contents to tmp_dst
        with TemporaryDirectory() as tmp_dst:
            f = LocalFileSystem(basepath=str(tmp_path))

            await f.get_directory(from_path=tmp_path, local_path=tmp_dst)
            assert set(os.listdir(tmp_dst)) == set(parent_contents)
            assert set(os.listdir(Path(tmp_dst) / sub_dir_name)) == set(child_contents)

    async def test_dir_contents_copied_correctly_with_get_directory_relative_from_path(
        self, tmp_path
    ):
        sub_dir_name = "puppy"

        _, child_contents = setup_test_directory(tmp_path, sub_dir_name)
        # move file contents to tmp_dst
        with TemporaryDirectory() as tmp_dst:
            f = LocalFileSystem(basepath=str(tmp_path))

            await f.get_directory(from_path=sub_dir_name, local_path=tmp_dst)
            assert set(os.listdir(tmp_dst)) == set(child_contents)

    async def test_dir_contents_copied_correctly_with_put_directory(self, tmp_path):
        sub_dir_name = "puppy"

        parent_contents, child_contents = setup_test_directory(tmp_path, sub_dir_name)
        # move file contents to tmp_dst
        with TemporaryDirectory() as tmp_dst:
            f = LocalFileSystem(basepath=Path(tmp_dst).parent)

            await f.put_directory(
                local_path=tmp_path,
                to_path=tmp_dst,
            )

            assert set(os.listdir(tmp_dst)) == set(parent_contents)
            assert set(os.listdir(Path(tmp_dst) / sub_dir_name)) == set(child_contents)

    async def test_to_path_modifies_base_path_correctly(self, tmp_path):
        sub_dir_name = "puppy"

        parent_contents, child_contents = setup_test_directory(tmp_path, sub_dir_name)
        # move file contents to tmp_dst
        with TemporaryDirectory() as tmp_dst:
            # Do not include final destination dir in the basepath
            f = LocalFileSystem(basepath=Path(tmp_dst).parent)

            # add final destination_dir
            await f.put_directory(
                local_path=tmp_path,
                to_path=Path(tmp_dst).name,
            )

            # Make sure that correct destination was reached at <basepath>/<to_path>
            assert set(os.listdir(tmp_dst)) == set(parent_contents)
            assert set(os.listdir(Path(tmp_dst) / sub_dir_name)) == set(child_contents)

    async def test_to_path_raises_error_when_not_in_basepath(self, tmp_path):
        f = LocalFileSystem(basepath=tmp_path)
        outside_path = "~/puppy"
        with pytest.raises(
            ValueError, match="Provided path .* is outside of the base path.*"
        ):
            await f.put_directory(to_path=outside_path)

    async def test_dir_contents_copied_correctly_with_put_directory_and_file_pattern(
        self, tmp_path
    ):
        """Make sure that ignore file behaves properly."""

        sub_dir_name = "puppy"

        parent_contents, child_contents = setup_test_directory(tmp_path, sub_dir_name)

        # ignore .py files
        ignore_fpath = Path(tmp_path) / ".ignore"
        with open(ignore_fpath, "w") as f:
            f.write("*.py")

        # contents without .py files
        expected_contents = os.listdir(tmp_path)

        # add .py files
        with open(Path(tmp_path) / "dog.py", "w") as f:
            f.write("pass")

        with open(Path(tmp_path) / sub_dir_name / "cat.py", "w") as f:
            f.write("pass")

        # move file contents to tmp_dst
        with TemporaryDirectory() as tmp_dst:
            f = LocalFileSystem(basepath=Path(tmp_dst).parent)

            await f.put_directory(
                local_path=tmp_path, to_path=tmp_dst, ignore_file=ignore_fpath
            )
            assert set(os.listdir(tmp_dst)) == set(expected_contents)
            assert set(os.listdir(Path(tmp_dst) / sub_dir_name)) == set(child_contents)

    async def test_dir_contents_copied_correctly_with_put_directory_and_directory_pattern(
        self, tmp_path
    ):
        """Make sure that ignore file behaves properly."""

        sub_dir_name = "puppy"
        skip_sub_dir = "kitty"

        parent_contents, child_contents = setup_test_directory(tmp_path, sub_dir_name)

        # ignore .py files
        ignore_fpath = Path(tmp_path) / ".ignore"
        with open(ignore_fpath, "w") as f:
            f.write(f"**/{skip_sub_dir}/*")

        skip_sub_dir_path = Path(tmp_path) / skip_sub_dir
        os.mkdir(skip_sub_dir_path)

        # add file to sub-directory
        f2_name = "kitty-cat.txt"
        f2_path = skip_sub_dir_path / f2_name
        f2 = open(f2_path, "w")
        f2.close()

        expected_parent_contents = os.listdir(tmp_path)
        # move file contents to tmp_dst
        with TemporaryDirectory() as tmp_dst:
            f = LocalFileSystem(basepath=Path(tmp_dst).parent)

            await f.put_directory(
                local_path=tmp_path, to_path=tmp_dst, ignore_file=ignore_fpath
            )
            assert set(os.listdir(tmp_dst)) == set(expected_parent_contents)
            assert set(os.listdir(Path(tmp_dst) / sub_dir_name)) == set(child_contents)

    async def test_async_dispatch_methods_work_in_async_context(self, tmp_path):
        """Test that async_dispatch methods work correctly when called from async context"""
        fs = LocalFileSystem(basepath=str(tmp_path))

        # Test write_path/read_path
        await fs.write_path("test.txt", content=b"hello async")
        content = await fs.read_path("test.txt")
        assert content == b"hello async"

        # Test get_directory/put_directory
        src_dir = tmp_path / "src"
        src_dir.mkdir()
        (src_dir / "file.txt").write_text("test content")

        await fs.put_directory(local_path=str(src_dir), to_path="dst")

        result_dir = tmp_path / "result"
        result_dir.mkdir()
        await fs.get_directory(from_path="dst", local_path=str(result_dir))

        assert (result_dir / "file.txt").read_text() == "test content"

    def test_async_dispatch_methods_work_in_sync_context(self, tmp_path):
        """Test that async_dispatch methods work correctly when called from sync context"""
        fs = LocalFileSystem(basepath=str(tmp_path))

        # Test write_path/read_path - should use sync implementation
        fs.write_path("test.txt", content=b"hello sync")
        content = fs.read_path("test.txt")
        assert content == b"hello sync"

        # Test get_directory/put_directory - should use sync implementation
        src_dir = tmp_path / "src"
        src_dir.mkdir()
        (src_dir / "file.txt").write_text("test content")

        fs.put_directory(local_path=str(src_dir), to_path="dst")

        result_dir = tmp_path / "result"
        result_dir.mkdir()
        fs.get_directory(from_path="dst", local_path=str(result_dir))

        assert (result_dir / "file.txt").read_text() == "test content"

    async def test_get_directory_preserves_symlinks(self, tmp_path):
        """Test that get_directory preserves symlinks instead of following them.

        This verifies the fix for issue #7868 where symlinks were being resolved
        and their target files copied, potentially exposing sensitive files.
        """
        # Create source directory structure
        src_dir = tmp_path / "src"
        src_dir.mkdir()

        # Create a real file
        real_file = src_dir / "real_file.txt"
        real_file.write_text("real content")

        # Create a symlink within the source directory
        symlink_file = src_dir / "link_file.txt"
        symlink_file.symlink_to(real_file)

        # Create a destination directory
        dst_dir = tmp_path / "dst"
        dst_dir.mkdir()

        # Use LocalFileSystem to copy
        fs = LocalFileSystem(basepath=str(src_dir))
        await fs.get_directory(from_path=str(src_dir), local_path=str(dst_dir))

        # Verify the symlink is preserved as a symlink
        copied_symlink = dst_dir / "link_file.txt"
        assert copied_symlink.is_symlink(), "Symlink should be preserved as a symlink"

        # Verify the real file is copied
        copied_real = dst_dir / "real_file.txt"
        assert copied_real.exists()
        assert copied_real.read_text() == "real content"

    def test_get_directory_preserves_symlinks_sync(self, tmp_path):
        """Test that sync get_directory also preserves symlinks."""
        # Create source directory structure
        src_dir = tmp_path / "src"
        src_dir.mkdir()

        # Create a real file
        real_file = src_dir / "real_file.txt"
        real_file.write_text("real content")

        # Create a symlink within the source directory
        symlink_file = src_dir / "link_file.txt"
        symlink_file.symlink_to(real_file)

        # Create a destination directory
        dst_dir = tmp_path / "dst"
        dst_dir.mkdir()

        # Use LocalFileSystem to copy
        fs = LocalFileSystem(basepath=str(src_dir))
        fs.get_directory(from_path=str(src_dir), local_path=str(dst_dir))

        # Verify the symlink is preserved as a symlink
        copied_symlink = dst_dir / "link_file.txt"
        assert copied_symlink.is_symlink(), "Symlink should be preserved as a symlink"


class TestRemoteFileSystem:
    def test_must_contain_scheme(self):
        with pytest.raises(ValueError, match="must start with a scheme"):
            RemoteFileSystem(basepath="foo")

    def test_must_contain_net_location(self):
        with pytest.raises(
            ValueError, match="must include a location after the scheme"
        ):
            RemoteFileSystem(basepath="memory://")

    def test_settings_are_passed_to_fsspec_implementation(self):
        settings = {"custom_option": "value"}
        fs = RemoteFileSystem(basepath="memory://root", settings=settings)
        assert fs.filesystem.storage_options == settings

    async def test_read_write_roundtrip(self):
        fs = RemoteFileSystem(basepath="memory://root")
        path = await fs.write_path("test.txt", content=b"hello")
        assert path.endswith("test.txt")
        assert await fs.read_path("test.txt") == b"hello"

    async def test_read_write_roundtrip_sync(self):
        fs = RemoteFileSystem(basepath="memory://root")
        path: str = await fs.write_path("test.txt", content=b"hello")
        assert path.endswith("test.txt")
        assert await fs.read_path("test.txt") == b"hello"

    async def test_write_with_missing_directory_succeeds(self):
        fs = RemoteFileSystem(basepath="memory://root/")
        await fs.write_path("memory://root/folder/test.txt", content=b"hello")
        assert await fs.read_path("folder/test.txt") == b"hello"

    async def test_write_outside_of_basepath_netloc(self):
        fs = RemoteFileSystem(basepath="memory://foo")
        with pytest.raises(ValueError, match="is outside of the base path"):
            await fs.write_path("memory://bar/test.txt", content=b"hello")

    async def test_write_outside_of_basepath_subpath(self):
        fs = RemoteFileSystem(basepath="memory://root/foo")
        with pytest.raises(ValueError, match="is outside of the base path"):
            await fs.write_path("memory://root/bar/test.txt", content=b"hello")

    async def test_write_to_different_scheme(self):
        fs = RemoteFileSystem(basepath="memory://foo")
        with pytest.raises(
            ValueError,
            match=(
                "with scheme 'file' must use the same scheme as the base path 'memory'"
            ),
        ):
            await fs.write_path("file://foo/test.txt", content=b"hello")

    async def test_read_fails_does_not_exist(self):
        fs = RemoteFileSystem(basepath="memory://root")
        with pytest.raises(FileNotFoundError):
            await fs.read_path("foo/bar")

    async def test_resolve_path(self):
        base = "memory://root"
        fs = RemoteFileSystem(basepath=base)

        assert fs._resolve_path(base) == base + "/"
        assert fs._resolve_path(f"{base}/subdir") == f"{base}/subdir"
        assert fs._resolve_path("subdirectory") == f"{base}/subdirectory"

    async def test_resolve_path_nested_basepath(self):
        base = "memory://root/prefix"
        fs = RemoteFileSystem(basepath=base)

        assert fs._resolve_path(base) == "memory://root/prefix/"
        assert fs._resolve_path("memory://root/prefix/") == "memory://root/prefix/"
        assert (
            fs._resolve_path("memory://root/prefix/folder/test.txt")
            == "memory://root/prefix/folder/test.txt"
        )
        assert fs._resolve_path("folder/test.txt") == f"{base}/folder/test.txt"

    async def test_write_outside_of_basepath_sibling_prefix(self):
        fs = RemoteFileSystem(basepath="memory://root/foo")
        with pytest.raises(ValueError, match="is outside of the base path"):
            await fs.write_path("memory://root/foobar/test.txt", content=b"hello")

    @pytest.mark.parametrize(
        "path",
        [
            "memory://root/prefix/../other/file.txt",
            "memory://root/prefix/%2e%2e/other/file.txt",
            "memory://root/prefix/.%2e/other/file.txt",
            "memory://root/prefix/%2e./other/file.txt",
            "memory://root/prefix%2f%2e%2e/other/file.txt",
            "memory://root/prefix/folder/..",
            "memory://root/prefix/folder/../file.txt",
            "memory://root/prefix\\..\\other\\file.txt",
            "memory://root/prefix/..\\other/file.txt",
            "memory://root/prefix\\..\\other\\",
            "memory://root/prefix\\folder\\..\\file.txt",
            "memory://root/prefix%5c..%5cother/file.txt",
        ],
    )
    async def test_write_path_rejects_dot_segment_traversal(self, path):
        fs = RemoteFileSystem(basepath="memory://root/prefix")
        with pytest.raises(ValueError, match="is outside of the base path"):
            await fs.write_path(path, content=b"hello")

    @pytest.mark.parametrize(
        "path",
        [
            "memory://root/pre%66ix/escape.txt",
            "memory://root/prefix%2Fchild.txt",
            "memory://root/prefix%2Ffolder/escape.txt",
            "memory://root/prefix%2e/escape.txt",
            "memory://root/prefix%2e%2e/escape.txt",
        ],
    )
    async def test_write_path_rejects_encoded_prefix_spoofs(self, path):
        fs = RemoteFileSystem(basepath="memory://root/prefix")
        with pytest.raises(ValueError, match="is outside of the base path"):
            await fs.write_path(path, content=b"hello")

    async def test_write_path_encoded_base_prefix_roundtrip(self):
        base = "memory://root/prefix%20space"
        fs = RemoteFileSystem(basepath=base)

        path = await fs.write_path(
            "memory://root/prefix%20space/folder/test.txt", content=b"hello"
        )
        assert path == "memory://root/prefix%20space/folder/test.txt"
        assert await fs.read_path("folder/test.txt") == b"hello"
        assert (
            await fs.read_path("memory://root/prefix%20space/folder/test.txt")
            == b"hello"
        )

    async def test_write_path_distinct_keys_not_aliased(self):
        fs = RemoteFileSystem(basepath="memory://root")
        await fs.write_path("memory://root/a//b.txt", content=b"first")
        await fs.write_path("memory://root/a/b.txt", content=b"second")
        await fs.write_path("memory://root/a/./b.txt", content=b"third")
        await fs.write_path("memory://root/a\\b.txt", content=b"fourth")

        assert await fs.read_path("memory://root/a//b.txt") == b"first"
        assert await fs.read_path("memory://root/a/b.txt") == b"second"
        assert await fs.read_path("memory://root/a/./b.txt") == b"third"
        assert await fs.read_path("memory://root/a\\b.txt") == b"fourth"

    async def test_write_outside_of_basepath_case_different_netloc(self):
        fs = RemoteFileSystem(basepath="memory://root/prefix")
        with pytest.raises(ValueError, match="is outside of the base path"):
            await fs.write_path("memory://ROOT/prefix/file.txt", content=b"hello")

    @pytest.mark.parametrize("char", ["\r", "\n", "\t"])
    async def test_write_path_with_control_characters(self, char):
        fs = RemoteFileSystem(basepath="memory://root/prefix")

        # Control characters in the path are stripped by urlsplit.
        path = f"memory://root/prefix/folder/{char}test.txt"
        result = await fs.write_path(path, content=b"hello")
        assert char not in result
        assert result == "memory://root/prefix/folder/test.txt"
        assert await fs.read_path(path) == b"hello"

        # Control characters in the netloc are stripped by urlsplit.
        path = f"memory://root{char}/prefix/folder/test.txt"
        result = await fs.write_path(path, content=b"hello")
        assert char not in result
        assert result == "memory://root/prefix/folder/test.txt"
        assert await fs.read_path(path) == b"hello"

    async def test_write_path_mixed_case_scheme_roundtrip(self):
        fs = RemoteFileSystem(basepath="memory://root/prefix")
        path = await fs.write_path(
            "MEMORY://root/prefix/folder/test.txt", content=b"hello"
        )
        assert path == "memory://root/prefix/folder/test.txt"
        assert await fs.read_path("folder/test.txt") == b"hello"
        assert await fs.read_path("MEMORY://root/prefix/folder/test.txt") == b"hello"

    async def test_put_directory_flat(self):
        fs = RemoteFileSystem(basepath="memory://flat")
        await fs.put_directory(
            os.path.join(TEST_PROJECTS_DIR, "flat-project"),
            ignore_file=os.path.join(
                TEST_PROJECTS_DIR, "flat-project", ".prefectignore"
            ),
        )
        copied_files = set(fs.filesystem.glob("/flat/**"))

        # fsspec>=2023.9 includes the root directory when performing a ** glob, which
        # isn't relevant to this test, we're just looking at files beneath the root
        copied_files.discard("/flat")

        assert copied_files == {
            "/flat/explicit_relative.py",
            "/flat/implicit_relative.py",
            "/flat/shared_libs.py",
        }

    @pytest.fixture
    def tree_project(self, tmp_path: Path) -> Path:
        # Other tests import modules from tree-project, which concurrently writes
        # `__pycache__` entries into the shared directory under xdist; use a
        # private copy so the directory contents can't change mid-test.
        return Path(
            shutil.copytree(
                TEST_PROJECTS_DIR / "tree-project",
                tmp_path / "tree-project",
                ignore=shutil.ignore_patterns("__pycache__"),
            )
        )

    async def test_put_directory_tree(self, tree_project: Path):
        fs = RemoteFileSystem(basepath="memory://tree")
        await fs.put_directory(
            str(tree_project),
            ignore_file=str(tree_project / ".prefectignore"),
        )
        copied_files = set(fs.filesystem.glob("/tree/**"))

        # fsspec>=2023.9 includes the root directory when performing a ** glob, which
        # isn't relevant to this test, we're just looking at files beneath the root
        copied_files.discard("/tree")

        assert copied_files == {
            "/tree/imports",
            "/tree/imports/explicit_relative.py",
            "/tree/imports/implicit_relative.py",
            "/tree/shared_libs",
            "/tree/shared_libs/bar.py",
            "/tree/shared_libs/foo.py",
            "/tree/.hidden",
        }

    async def test_put_directory_put_file_count(self, tree_project: Path):
        ignore_file = str(tree_project / ".prefectignore")

        # Put files
        fs = RemoteFileSystem(basepath="memory://tree")
        num_files_put = await fs.put_directory(
            str(tree_project),
            ignore_file=ignore_file,
        )

        # Expected files
        ignore_patterns = Path(ignore_file).read_text().splitlines(keepends=False)
        included_files = prefect.utilities.filesystem.filter_files(
            str(tree_project),
            ignore_patterns,
            include_dirs=False,
        )
        num_files_expected = len(included_files)

        assert num_files_put == num_files_expected

    @pytest.mark.parametrize("sync", [False, True])
    @pytest.mark.parametrize("with_ignore_file", [False, True])
    async def test_put_directory_follows_directory_symlinks(
        self, tmp_path: Path, sync: bool, with_ignore_file: bool
    ):
        """Follow directory and file symlinks (including hidden files) and apply ignore rules inside them."""
        project = tmp_path / "project"
        project.mkdir()
        (project / "flow.py").write_bytes(b"flow")

        shared = tmp_path / "shared"
        shared.mkdir()
        (shared / "helper.py").write_bytes(b"helper")
        (shared / ".hidden").write_bytes(b"hidden")
        (shared / "ignored.log").write_bytes(b"log")
        (project / "lib").symlink_to(shared, target_is_directory=True)

        external_file = tmp_path / "external.py"
        external_file.write_bytes(b"external")
        (project / "linked.py").symlink_to(external_file)

        ignore_file = None
        if with_ignore_file:
            ignore_path = tmp_path / ".prefectignore"
            ignore_path.write_text("*.log\n")
            ignore_file = str(ignore_path)

        base = f"memory://{tmp_path.name}/symlink-{sync}-{with_ignore_file}"
        fs = RemoteFileSystem(basepath=base)

        if sync:
            count = fs.put_directory(str(project), ignore_file=ignore_file, _sync=True)
        else:
            count = await fs.aput_directory(str(project), ignore_file=ignore_file)

        expected = {
            "flow.py": b"flow",
            "linked.py": b"external",
            "lib/helper.py": b"helper",
            "lib/.hidden": b"hidden",
        }
        if not with_ignore_file:
            expected["lib/ignored.log"] = b"log"

        assert count == len(expected)
        for rel_path, content in expected.items():
            assert await fs.aread_path(rel_path) == content
        if with_ignore_file:
            with pytest.raises(FileNotFoundError):
                await fs.aread_path("lib/ignored.log")

    @pytest.mark.unix
    @pytest.mark.parametrize("sync", [False, True])
    async def test_put_directory_skips_cyclic_and_broken_symlinks(
        self,
        tmp_path: Path,
        caplog: pytest.LogCaptureFixture,
        sync: bool,
    ):
        """Fall back safely on a directory symlink cycle without uploading non-file entries."""
        project = tmp_path / "project"
        src = project / "src"
        src.mkdir(parents=True)
        (src / "flow.py").write_bytes(b"flow")
        (src / "root_link").symlink_to(project, target_is_directory=True)
        (project / "dangling_file").symlink_to(tmp_path / "missing.txt")
        (project / "dangling_dir").symlink_to(
            tmp_path / "missing_dir", target_is_directory=True
        )

        fs = RemoteFileSystem(basepath=f"memory://{tmp_path.name}/cycle-{sync}")
        with caplog.at_level(logging.WARNING):
            if sync:
                count = fs.put_directory(str(project), _sync=True)
            else:
                count = await fs.aput_directory(str(project))

        assert count == 1
        assert await fs.aread_path("src/flow.py") == b"flow"
        assert "Not following symlinks" in caplog.text
        for skipped in ("src/root_link", "dangling_file", "dangling_dir"):
            with pytest.raises(FileNotFoundError):
                await fs.aread_path(skipped)

    @pytest.mark.parametrize("null_value", {None, ""})
    async def test_get_directory_empty_local_path_uses_cwd(
        self, tmp_path: Path, null_value
    ):
        """Check that contents are copied to the CWD when no `local_path` is provided."""

        # Construct the `from` directory
        from_path = tmp_path / "from"
        from_path.mkdir()
        (from_path / "test").touch()

        # Construct a clean working directory
        cwd = tmp_path / "working"
        cwd.mkdir()

        fs = LocalFileSystem(basepath=str(tmp_path))
        with tmpchdir(cwd):
            await fs.get_directory(from_path=str(from_path), local_path=null_value)

        assert (cwd / "test").exists()

    async def test_get_directory_always_adds_trailing_slash(self):
        """Ensure trailing slashes are added for Cloud storage compatibility."""
        fs = RemoteFileSystem(basepath="memory://root")
        await fs.write_path("memory://root/folder/test.txt", content=b"hello")

        fs._filesystem = MagicMock()
        await fs.get_directory(from_path="memory://root/folder", local_path=None)

        assert fs.filesystem.get.call_args[0][0] == "memory://root/folder/"

    @pytest.mark.parametrize("null_value", {None, ""})
    async def test_get_directory_empty_from_path_uses_basepath(
        self, tmp_path: Path, null_value
    ):
        """Check that directory contents are copied from the basepath when no `from_path`
        is provided.
        """
        # Construct a clean directory to copy to
        local_path = tmp_path / "local"
        local_path.mkdir()

        # Construct a working directory with contents to copy
        base_path = tmp_path / "base"
        base_path.mkdir()
        (base_path / "test").touch()

        with tmpchdir(tmp_path):
            fs = LocalFileSystem(basepath=base_path)
            await fs.get_directory(from_path=null_value, local_path=local_path)
        assert (local_path / "test").exists()

    @pytest.mark.parametrize("null_value", {None, ""})
    async def test_put_directory_empty_local_path_uses_cwd(
        self, tmp_path: Path, null_value
    ):
        """Check that CWD is used as the source when no `local_path` is provided."""

        # Construct a clean directory to copy to
        to_path = tmp_path / "to"
        to_path.mkdir()

        # Construct a working directory with contents to copy
        cwd = tmp_path / "working"
        cwd.mkdir()
        (cwd / "test").touch()

        fs = LocalFileSystem(basepath=tmp_path)
        with tmpchdir(cwd):
            await fs.put_directory(to_path=str(to_path), local_path=null_value)

        assert (to_path / "test").exists()

    @pytest.mark.parametrize("null_value", {None, ""})
    async def test_put_directory_empty_from_path_uses_basepath(
        self, tmp_path: Path, null_value
    ):
        """Check that directory contents are copied to the basepath when no `to_path` is
        provided.
        """
        # Construct a local path with contents to copy
        local_path = tmp_path / "local"
        local_path.mkdir()
        (local_path / "test").touch()

        # Construct a clean basepath directory
        base_path = tmp_path / "base"
        base_path.mkdir()

        with tmpchdir(tmp_path):
            fs = LocalFileSystem(basepath=base_path)
            await fs.put_directory(to_path=null_value, local_path=local_path)
        assert (local_path / "test").exists()


class TestRemoteFileSystemAsyncDispatch:
    """Tests for the RemoteFileSystem async_dispatch migration."""

    def test_has_async_methods(self):
        """Verify RemoteFileSystem has async method variants."""
        assert hasattr(RemoteFileSystem, "aget_directory")
        assert hasattr(RemoteFileSystem, "aput_directory")
        assert hasattr(RemoteFileSystem, "aread_path")
        assert hasattr(RemoteFileSystem, "awrite_path")

    def test_has_aio_attributes(self):
        """Verify .aio backward compatibility attributes exist."""
        assert hasattr(RemoteFileSystem.get_directory, "aio")
        assert hasattr(RemoteFileSystem.put_directory, "aio")
        assert hasattr(RemoteFileSystem.read_path, "aio")
        assert hasattr(RemoteFileSystem.write_path, "aio")

    def test_sync_read_write_works(self):
        """Test sync read/write with memory filesystem."""
        fs = RemoteFileSystem(basepath="memory://test-sync/")
        fs.write_path("test.txt", b"hello sync")
        content = fs.read_path("test.txt")
        assert content == b"hello sync"

    async def test_async_read_write_works(self):
        """Test async read/write with memory filesystem."""
        fs = RemoteFileSystem(basepath="memory://test-async/")
        await fs.write_path("test.txt", b"hello async")
        content = await fs.read_path("test.txt")
        assert content == b"hello async"

    async def test_explicit_async_methods_work(self):
        """Test explicit async methods (aread_path, awrite_path)."""
        fs = RemoteFileSystem(basepath="memory://test-explicit/")
        await fs.awrite_path("test.txt", b"hello explicit")
        content = await fs.aread_path("test.txt")
        assert content == b"hello explicit"

    async def test_dispatch_returns_coroutine_in_async_context(self):
        """Test that sync methods return coroutine in async context."""
        import inspect

        fs = RemoteFileSystem(basepath="memory://test-dispatch/")

        result = fs.write_path("test.txt", b"dispatch test")
        assert inspect.iscoroutine(result)
        await result

        result = fs.read_path("test.txt")
        assert inspect.iscoroutine(result)
        content = await result
        assert content == b"dispatch test"

    def test_sync_get_directory_works(self, tmp_path):
        """Test sync get_directory with memory filesystem."""
        fs = RemoteFileSystem(basepath="memory://test-get-dir/")
        fs.write_path("subdir/test.txt", b"hello")

        local_dir = tmp_path / "local"
        local_dir.mkdir()

        fs.get_directory(
            from_path="memory://test-get-dir/subdir/", local_path=str(local_dir)
        )
        assert (local_dir / "test.txt").read_bytes() == b"hello"

    async def test_async_get_directory_works(self, tmp_path):
        """Test async get_directory with memory filesystem."""
        fs = RemoteFileSystem(basepath="memory://test-aget-dir/")
        await fs.write_path("subdir/test.txt", b"hello async")

        local_dir = tmp_path / "local"
        local_dir.mkdir()

        await fs.get_directory(
            from_path="memory://test-aget-dir/subdir/", local_path=str(local_dir)
        )
        assert (local_dir / "test.txt").read_bytes() == b"hello async"

    def test_sync_put_directory_works(self, tmp_path):
        """Test sync put_directory with memory filesystem."""
        fs = RemoteFileSystem(basepath="memory://test-put-dir/")

        local_dir = tmp_path / "local"
        local_dir.mkdir()
        (local_dir / "test.txt").write_bytes(b"hello put")

        count = fs.put_directory(local_path=str(local_dir), to_path="uploaded/")
        assert count == 1

        content = fs.read_path("uploaded/test.txt")
        assert content == b"hello put"

    async def test_async_put_directory_works(self, tmp_path):
        """Test async put_directory with memory filesystem."""
        fs = RemoteFileSystem(basepath="memory://test-aput-dir/")

        local_dir = tmp_path / "local"
        local_dir.mkdir()
        (local_dir / "test.txt").write_bytes(b"hello aput")

        count = await fs.put_directory(local_path=str(local_dir), to_path="uploaded/")
        assert count == 1

        content = await fs.read_path("uploaded/test.txt")
        assert content == b"hello aput"

    def test_sync_put_directory_without_overwrite_raises_for_existing_file(
        self, tmp_path: Path
    ):
        fs = RemoteFileSystem(basepath="memory://test-put-dir-no-overwrite/")

        local_dir = tmp_path / "local"
        local_dir.mkdir()
        local_file = local_dir / "test.txt"
        local_file.write_bytes(b"original")
        fs.put_directory(local_path=str(local_dir), to_path="uploaded/")

        local_file.write_bytes(b"replacement")
        with pytest.raises(FileExistsError, match="test.txt"):
            fs.put_directory(
                local_path=str(local_dir), to_path="uploaded/", overwrite=False
            )

        assert fs.read_path("uploaded/test.txt") == b"original"

    def test_sync_put_directory_without_overwrite_uploads_new_files(
        self, tmp_path: Path
    ):
        fs = RemoteFileSystem(basepath="memory://test-put-dir-no-overwrite-new/")

        local_dir = tmp_path / "local"
        local_dir.mkdir()
        (local_dir / "test.txt").write_bytes(b"hello")

        count = fs.put_directory(
            local_path=str(local_dir), to_path="uploaded/", overwrite=False
        )

        assert count == 1
        assert fs.read_path("uploaded/test.txt") == b"hello"

    def test_sync_put_directory_overwrites_existing_file_by_default(
        self, tmp_path: Path
    ):
        fs = RemoteFileSystem(basepath="memory://test-put-dir-overwrite/")

        local_dir = tmp_path / "local"
        local_dir.mkdir()
        local_file = local_dir / "test.txt"
        local_file.write_bytes(b"original")
        fs.put_directory(local_path=str(local_dir), to_path="uploaded/")

        local_file.write_bytes(b"replacement")
        fs.put_directory(local_path=str(local_dir), to_path="uploaded/")

        assert fs.read_path("uploaded/test.txt") == b"replacement"

    async def test_async_put_directory_without_overwrite_raises_for_existing_file(
        self, tmp_path: Path
    ):
        fs = RemoteFileSystem(basepath="memory://test-aput-dir-no-overwrite/")

        local_dir = tmp_path / "local"
        local_dir.mkdir()
        local_file = local_dir / "test.txt"
        local_file.write_bytes(b"original")
        await fs.aput_directory(local_path=str(local_dir), to_path="uploaded/")

        local_file.write_bytes(b"replacement")
        with pytest.raises(FileExistsError, match="test.txt"):
            await fs.aput_directory(
                local_path=str(local_dir), to_path="uploaded/", overwrite=False
            )

        assert await fs.aread_path("uploaded/test.txt") == b"original"


try:
    import fsspec.implementations.smb  # noqa: F401

    HAS_SMB = True
except ImportError:
    HAS_SMB = False


@pytest.mark.skipif(not HAS_SMB, reason="requires fsspec[smb]")
class TestSMB:
    @pytest.fixture
    def smb_block(self):
        # This SMB block configuration will be used to generate the basepath
        # e.g., smb://my.smb.server.edu/prefect/storage
        return SMB(
            share_path="/prefect/storage",
            smb_host="my.smb.server.edu",
            smb_username="testuser",
            smb_password="testpassword",
        )

    @patch("fsspec.implementations.smb.smbclient")
    async def test_write_path_constructs_good_unc_path(self, mock_smbclient, smb_block):
        """
        This test reproduces the issue where RemoteFileSystem passes a full URI
        to the underlying fsspec SMBFileSystem, causing a malformed UNC path
        to be constructed, which leads to connection errors.
        """
        # Mock the session registration to avoid actual network calls during
        # the initialization of fsspec's SMBFileSystem.
        mock_smbclient.register_session.return_value = None

        # Mock open_file to prevent any actual file writing attempts. We only
        # care about the directory creation logic.
        mock_smbclient.open_file.return_value = MagicMock()

        # Call the write_path method. This is where the incorrect path
        # construction happens internally.
        await smb_block.write_path("test-dir/test-file.txt", content=b"hello")

        # `RemoteFileSystem.write_path` calls `makedirs` on the fsspec filesystem,
        # which in turn calls `smbclient.makedirs`. We assert that this was called.
        mock_smbclient.makedirs.assert_called_once()

        # Now, we inspect the path that was passed to the mocked `smbclient.makedirs`.
        call_args, _ = mock_smbclient.makedirs.call_args
        unc_path = call_args[0]

        # This is the core of the test. The bug causes the full URI to be passed
        # to fsspec, which then prepends the host again, creating a malformed path.
        # e.g. \\my.smb.server.edu\smb:\\my.smb.server.edu\prefect\storage\test-dir
        assert unc_path.count(smb_block.smb_host) == 1, (
            "The host name should not be duplicated"
        )
        assert unc_path == r"\\my.smb.server.edu\prefect\storage\test-dir"

    @patch("fsspec.implementations.smb.smbclient")
    async def test_put_directory_overwrites_existing_files(
        self, mock_smbclient: MagicMock, smb_block: SMB, tmp_path: Path
    ):
        mock_smbclient.register_session.return_value = None
        mock_smbclient.open_file.return_value = MagicMock()
        (tmp_path / "flow.py").write_text("print('hello')")

        count = await smb_block.aput_directory(local_path=str(tmp_path))

        assert count == 1
        mock_smbclient.open_file.assert_called_once()
        call_args, call_kwargs = mock_smbclient.open_file.call_args
        assert call_args[0] == r"\\my.smb.server.edu\prefect\storage\flow.py"
        assert "overwrite" not in call_kwargs
