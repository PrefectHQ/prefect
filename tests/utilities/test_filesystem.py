import logging
import os
import threading
from pathlib import Path, PosixPath, WindowsPath

import pytest

from prefect.utilities.filesystem import (
    chdir_lock,
    filter_files,
    get_open_file_limit,
    relative_path_to_current_platform,
    tmpchdir,
    to_display_path,
)


class TestFilterFiles:
    @pytest.fixture
    async def messy_dir(self, tmpdir):
        "Returns a full list of files and directories in a temp directory."
        # some top-level files
        tmpdir.ensure("README.md")
        tmpdir.ensure("config.json")
        tmpdir.ensure("setup.py")
        tmpdir.ensure(".env")
        tmpdir.ensure("__init__.py")

        # a venv directory
        tmpdir.mkdir("venv")
        tmpdir.ensure("venv/setup.py")
        tmpdir.ensure("venv/.env")
        tmpdir.ensure("venv/config.json")
        tmpdir.ensure("venv/.secret")
        tmpdir.mkdir("venv/__pycache__")
        tmpdir.ensure("venv/__pycache__/file.pyc")

        # a utilities directory
        tmpdir.mkdir("utilities")
        tmpdir.mkdir("utilities/__pycache__")
        tmpdir.ensure("utilities/__pycache__/hel28.pyc")
        tmpdir.ensure("utilities/README.md")
        tmpdir.ensure("utilities/__init__.py")
        tmpdir.ensure("utilities/helpers.py")

        path = Path(tmpdir)
        all_files = {str(p.relative_to(tmpdir)) for p in path.rglob("*")}
        assert "README.md" in all_files  # ensure directory is populated
        return all_files

    async def test_default_includes_all_files_and_dirs(self, tmpdir, messy_dir):
        assert filter_files(root=tmpdir) == messy_dir

    async def test_filter_out_dirs(self, tmpdir, messy_dir):
        assert filter_files(root=tmpdir, include_dirs=False) == {
            p for p in messy_dir if not Path(tmpdir / p).is_dir()
        }

    async def test_simple_filetype_filter(self, tmpdir, messy_dir):
        filtered = filter_files(tmpdir, ignore_patterns=["*.py"])
        assert "README.md" in filtered
        assert "venv" in filtered
        assert str(Path("venv/config.json")) in filtered
        assert str(Path("utilities/README.md")) in filtered
        assert {f for f in filtered if f.endswith(".py")} == set()

    async def test_simple_filetype_filter_with_ignore_dirs(self, tmpdir, messy_dir):
        filtered = filter_files(tmpdir, ignore_patterns=["*.py"], include_dirs=False)
        assert "README.md" in filtered
        assert "venv" not in filtered
        assert str(Path("venv/config.json")) in filtered
        assert str(Path("utilities/README.md")) in filtered
        assert {f for f in filtered if f.endswith(".py")} == set()

    async def test_simple_filetype_filter_with_override(self, tmpdir, messy_dir):
        filtered = filter_files(tmpdir, ignore_patterns=["*.py", "!*__init__.py"])
        assert "README.md" in filtered
        assert "venv" in filtered
        assert str(Path("venv/config.json")) in filtered
        assert str(Path("utilities/README.md")) in filtered
        assert {f for f in filtered if f.endswith(".py")} == {
            "__init__.py",
            str(Path("utilities/__init__.py")),
        }

    async def test_comments_and_empty_lines_are_ignored(self, tmpdir, messy_dir):
        filtered = filter_files(tmpdir, ignore_patterns=["*.py", "", "#!*__init__.py"])
        assert "README.md" in filtered
        assert {f for f in filtered if f.endswith(".py")} == set()

    async def test_override_order_matters(self, tmpdir, messy_dir):
        filtered = filter_files(tmpdir, ignore_patterns=["!*__init__.py", "*.py"])
        assert "README.md" in filtered
        assert str(Path("venv/config.json")) in filtered
        assert str(Path("utilities/README.md")) in filtered
        assert {f for f in filtered if f.endswith(".py")} == set()

    async def test_partial_directory_filter(self, tmpdir, messy_dir):
        filtered = filter_files(tmpdir, ignore_patterns=["utilities/*.md"])
        assert "README.md" in filtered
        assert "utilities" in filtered
        assert str(Path("utilities/__init__.py")) in filtered
        assert str(Path("utilities/README.md")) not in filtered

    @pytest.mark.parametrize("include_dirs", [True, False])
    async def test_full_directory_filter(self, tmpdir, messy_dir, include_dirs):
        tmpdir.ensure("utilities/venv")
        filtered = filter_files(
            tmpdir, ignore_patterns=["venv/**"], include_dirs=include_dirs
        )
        assert str(Path("utilities/venv")) in filtered
        expected = {"venv"} if include_dirs else set()
        assert {f for f in filtered if f.startswith("venv")} == expected

    @pytest.mark.parametrize("include_dirs", [True, False])
    async def test_alternate_directory_filter(self, tmpdir, messy_dir, include_dirs):
        filtered = filter_files(
            tmpdir, ignore_patterns=["__pycache__/"], include_dirs=include_dirs
        )
        assert "__init__.py" in filtered
        expected = (
            {str(Path("utilities/__pycache__")), str(Path("venv/__pycache__"))}
            if include_dirs
            else set()
        )
        assert {f for f in filtered if "pycache" in f} == expected

    async def test_negation_includes_parent_dirs(self, tmp_path):
        """Parent directories of negation-included files must be in the result
        so that copytree's ignore_func does not skip them."""
        (tmp_path / "workflows").mkdir()
        (tmp_path / "workflows" / "flow.py").write_text("print('hi')")
        (tmp_path / "other.txt").write_text("other")
        (tmp_path / ".prefectignore").write_text("")

        result = filter_files(
            root=str(tmp_path),
            ignore_patterns=["*", "!.prefectignore", "!workflows/", "!workflows/*"],
        )
        assert "workflows" in result
        assert any("flow.py" in f for f in result)

    @pytest.mark.parametrize("as_posix", [False, True])
    async def test_negation_includes_nested_parent_dirs(
        self, tmp_path: Path, as_posix: bool
    ):
        """All ancestor directories of a deeply-nested negation-included file
        must appear in the result."""
        (tmp_path / "a" / "b" / "c").mkdir(parents=True)
        (tmp_path / "a" / "b" / "c" / "file.py").write_text("print('hi')")

        result = filter_files(
            root=str(tmp_path),
            ignore_patterns=["*", "!a/b/c/file.py"],
            as_posix=as_posix,
        )
        expected = {"a", "a/b", "a/b/c", "a/b/c/file.py"}
        if not as_posix:
            expected = {str(Path(path)) for path in expected}
        assert result == expected

    @pytest.mark.parametrize("include_dirs", [True, False])
    @pytest.mark.parametrize("as_posix", [False, True])
    def test_path_format(self, tmp_path: Path, include_dirs: bool, as_posix: bool):
        (tmp_path / "a" / "b").mkdir(parents=True)
        (tmp_path / "a" / "b" / "file.py").write_text("print('hi')")
        (tmp_path / "a" / "b" / "ignored.txt").write_text("ignored")

        result = filter_files(
            str(tmp_path),
            ["a/b/ignored.txt"],
            include_dirs,
            as_posix=as_posix,
        )
        expected = {"a/b/file.py"}
        if include_dirs:
            expected |= {"a", "a/b"}
        if not as_posix:
            expected = {str(Path(path)) for path in expected}
        assert result == expected
        if not as_posix:
            # Existing callers can still compare str(relative_path) by default.
            assert (
                filter_files(str(tmp_path), ["a/b/ignored.txt"], include_dirs) == result
            )

    @pytest.mark.unix
    @pytest.mark.parametrize("as_posix", [False, True])
    def test_literal_backslash_in_filename(self, tmp_path: Path, as_posix: bool):
        filename = r"file\name.py"
        (tmp_path / filename).write_text("pass")
        assert filter_files(str(tmp_path), as_posix=as_posix) == {filename}

    @pytest.mark.unix
    async def test_symlink_cycle_does_not_raise(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ):
        """A directory symlink pointing back at an ancestor must not abort the walk.

        pathspec's default link-following traversal reaches the same real
        directory twice and raises `pathspec.util.RecursionError`, so
        `filter_files` returned nothing at all for the project.
        """
        src = tmp_path / "src"
        src.mkdir()
        (src / "flow.py").write_text("print('hello')")
        (src / "project-root").symlink_to(tmp_path, target_is_directory=True)

        with caplog.at_level(logging.WARNING):
            result = filter_files(root=str(tmp_path))

        assert str(Path("src") / "flow.py") in result
        # The symlink is listed as an entry, but nothing is reported from inside
        # it -- the same thing `git` does with a directory symlink.
        assert str(Path("src") / "project-root") in result
        assert not [f for f in result if "project-root" in f and f.count(os.sep) > 1]
        assert "Not following symlinks" in caplog.text

    @pytest.mark.unix
    async def test_symlink_without_cycle_is_still_followed(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ):
        """Only the walk that would have raised changes behavior.

        A link with no cycle must keep being descended into, so projects that
        symlink a shared directory in still get its files.
        """
        project = tmp_path / "project"
        project.mkdir()
        (project / "flow.py").write_text("print('hello')")
        shared = tmp_path / "shared"
        shared.mkdir()
        (shared / "helper.py").write_text("print('helper')")
        (project / "lib").symlink_to(shared, target_is_directory=True)

        with caplog.at_level(logging.WARNING):
            result = filter_files(root=str(project))

        assert str(Path("lib") / "helper.py") in result
        assert "Not following symlinks" not in caplog.text

    @pytest.mark.unix
    async def test_symlink_cycle_with_include_dirs_false(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ):
        """The `include_dirs=False` walk takes the same retry.

        `filter_files` runs a different pathspec traversal for each mode
        (`iter_tree_files` vs `iter_tree_entries`), so the cycle has to be
        covered in both or the fallback is only half tested. This mode also
        skips the parent-directory pass, so the symlink entry arrives on its
        own with no synthesised parents around it.
        """
        src = tmp_path / "src"
        src.mkdir()
        (src / "flow.py").write_text("print('hello')")
        (src / "project-root").symlink_to(tmp_path, target_is_directory=True)

        with caplog.at_level(logging.WARNING):
            result = filter_files(root=str(tmp_path), include_dirs=False)

        assert str(Path("src") / "flow.py") in result
        assert str(Path("src") / "project-root") in result
        # No directory entries at all in this mode, not even for the real
        # directory the cyclic link resolves to.
        assert "src" not in result
        assert "Not following symlinks" in caplog.text

    # Both cycle tests are unix-only. Creating a directory symlink on Windows
    # needs either developer mode or SeCreateSymbolicLinkPrivilege, which CI
    # runners do not have, and pathspec reports the cycle off `os.path.realpath`,
    # which resolves extended-length path prefixes differently there. The fix
    # itself is not platform-specific -- the retry is the same call everywhere --
    # but it is untested on Windows, which is worth knowing when reading these.


class TestPlatformSpecificRelpath:
    @pytest.mark.unix
    @pytest.mark.parametrize(
        "path_str,expected",
        [
            ("mypath.py:my_flow", "mypath.py:my_flow"),
            (r"my\test\path.py:my_flow", "my/test/path.py:my_flow"),
            ("my\\test\\path.py:my_flow", "my/test/path.py:my_flow"),
            ("my/test/path.py:my_flow", "my/test/path.py:my_flow"),
        ],
    )
    def test_paths_on_unix(self, path_str, expected):
        new_path = relative_path_to_current_platform(path_str)

        assert isinstance(new_path, PosixPath)
        assert str(new_path) == expected

    @pytest.mark.windows
    @pytest.mark.parametrize(
        "path_str,expected",
        [
            ("mypath.py:my_flow", "mypath.py:my_flow"),
            (r"my\test\path.py:my_flow", "my\\test\\path.py:my_flow"),
            ("my\\test\\path.py:my_flow", "my\\test\\path.py:my_flow"),
            ("my/test/path.py:my_flow", "my\\test\\path.py:my_flow"),
        ],
    )
    def test_paths_on_windows(self, path_str, expected):
        new_path = relative_path_to_current_platform(path_str)

        assert isinstance(new_path, WindowsPath)
        assert str(new_path) == expected


def test_get_open_file_limit():
    """
    Test that we can get the open file limit. Although this is a simple test, it
    ensures that the function works as expected on both Windows and Unix.
    """

    limit = get_open_file_limit()

    # The functions that check the open file limit on either Windows or Unix
    # have an 'Any' return type, so this assertion ensures any changes to the
    # function don't break its contract.
    assert isinstance(limit, int)

    # It shouldn't be possible to have a negative open file limit.
    assert limit >= 0

    # The open file limit should not equal the default value of 200
    # returned if an error occurs.
    assert limit != 200


@pytest.mark.skipif(os.name == "nt", reason="This is a Unix-specific test")
def test_get_open_file_limit_exception_unix(monkeypatch):
    import resource

    def mock_getrlimit(*args, **kwargs):
        raise OSError

    monkeypatch.setattr(resource, "getrlimit", mock_getrlimit)

    assert get_open_file_limit() == 200


@pytest.mark.skipif(os.name != "nt", reason="This is a Windows-specific test")
def test_get_open_file_limit_exception_windows(monkeypatch):
    import ctypes

    # General error when calling _getmaxstdio
    def mock_getmaxstdio_error(*args, **kwargs):
        raise OSError

    # Either ucrtbase or _getmaxstdio is missing
    def mock_getmaxstdio_missing(*args, **kwargs):
        raise AttributeError

    # Invalid argument(s) passed to _getmaxstdio
    def mock_getmaxstdio_invalid_args(*args, **kwargs):
        raise ValueError

    monkeypatch.setattr(ctypes.cdll.ucrtbase, "_getmaxstdio", mock_getmaxstdio_error)
    assert get_open_file_limit() == 200

    monkeypatch.setattr(ctypes.cdll.ucrtbase, "_getmaxstdio", mock_getmaxstdio_missing)
    assert get_open_file_limit() == 200

    monkeypatch.setattr(
        ctypes.cdll.ucrtbase, "_getmaxstdio", mock_getmaxstdio_invalid_args
    )
    assert get_open_file_limit() == 200


class TestTmpchdir:
    def test_changes_and_restores_working_directory(self, tmp_path: Path):
        original = Path.cwd()

        with tmpchdir(str(tmp_path)):
            assert Path.cwd() == tmp_path.resolve()

        assert Path.cwd() == original

    def test_nested_contexts_on_same_thread(self, tmp_path: Path):
        original = Path.cwd()
        outer = tmp_path / "outer"
        inner = tmp_path / "inner"
        outer.mkdir()
        inner.mkdir()

        with tmpchdir(str(outer)):
            assert Path.cwd() == outer.resolve()
            with tmpchdir(str(inner)):
                assert Path.cwd() == inner.resolve()
            assert Path.cwd() == outer.resolve()

        assert Path.cwd() == original

    def test_nested_contexts_restore_after_exception(self, tmp_path: Path):
        original = Path.cwd()
        outer = tmp_path / "outer"
        inner = tmp_path / "inner"
        outer.mkdir()
        inner.mkdir()

        with tmpchdir(str(outer)):
            with pytest.raises(ValueError, match="boom"), tmpchdir(str(inner)):
                raise ValueError("boom")
            assert Path.cwd() == outer.resolve()

        assert Path.cwd() == original

    def test_other_threads_are_excluded_while_context_is_active(self, tmp_path: Path):
        acquired_by_other_thread: list[bool] = []

        def try_acquire():
            acquired = chdir_lock.acquire(blocking=False)
            if acquired:
                chdir_lock.release()
            acquired_by_other_thread.append(acquired)

        with tmpchdir(str(tmp_path)):
            with tmpchdir(str(tmp_path)):
                thread = threading.Thread(target=try_acquire)
                thread.start()
                thread.join()
            assert acquired_by_other_thread == [False]

            thread = threading.Thread(target=try_acquire)
            thread.start()
            thread.join()
            assert acquired_by_other_thread == [False, False]

        thread = threading.Thread(target=try_acquire)
        thread.start()
        thread.join()
        assert acquired_by_other_thread == [False, False, True]


class TestToDisplayPath:
    def test_path_inside_explicit_relative_to(self, tmp_path: Path):
        target = tmp_path / "sub" / "file.txt"
        expected = str(Path("sub") / "file.txt")
        assert to_display_path(target, relative_to=tmp_path) == expected
        assert to_display_path(str(target), relative_to=str(tmp_path)) == expected

    def test_path_inside_cwd_with_default_relative_to(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ):
        monkeypatch.chdir(tmp_path)
        target = tmp_path / "nested" / "file.txt"
        assert to_display_path(target) == str(Path("nested") / "file.txt")

    def test_path_outside_explicit_relative_to_returns_absolute_path(
        self, tmp_path: Path
    ):
        project = tmp_path / "project"
        sibling = tmp_path / "other" / "file.txt"
        project.mkdir()

        assert to_display_path(sibling, relative_to=project) == str(sibling.resolve())
        assert to_display_path(tmp_path, relative_to=project) == str(tmp_path.resolve())

    def test_path_outside_cwd_with_default_relative_to_returns_absolute_path(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ):
        project = tmp_path / "project"
        outside = tmp_path / "outside.txt"
        project.mkdir()
        monkeypatch.chdir(project)

        assert to_display_path(outside) == str(outside.resolve())
        assert to_display_path(str(outside)) == str(outside.resolve())

    def test_path_equal_to_relative_to(self, tmp_path: Path):
        assert to_display_path(tmp_path, relative_to=tmp_path) == "."

    @pytest.mark.unix
    def test_root_path_returns_root_when_equal_length(self):
        assert to_display_path("/", relative_to="/") == "/"

    @pytest.mark.unix
    def test_resolves_symlinks(self, tmp_path: Path):
        project = tmp_path / "project"
        external = tmp_path / "external"
        project.mkdir()
        external.mkdir()

        inside_target = project / "real.txt"
        inside_target.write_text("hi")
        link_to_inside = external / "link_in.txt"
        link_to_inside.symlink_to(inside_target)
        assert to_display_path(link_to_inside, relative_to=project) == "real.txt"

        outside_target = external / "outside.txt"
        outside_target.write_text("hi")
        link_to_outside = project / "link_out.txt"
        link_to_outside.symlink_to(outside_target)
        assert to_display_path(link_to_outside, relative_to=project) == str(
            outside_target.resolve()
        )
