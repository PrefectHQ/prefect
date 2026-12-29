import asyncio
import contextlib
import errno
import json
import os
import signal
import socket
import subprocess
import sys
import tempfile
from collections.abc import AsyncIterator, Iterator
from pathlib import Path
from typing import Callable
from unittest.mock import MagicMock

import anyio
import httpx
import pytest
import readchar
from anyio.abc import Process
from fastapi.testclient import TestClient

from prefect.cli._server_utils import (
    SERVER_PID_FILE_NAME,
    _format_host_for_url,
    _resolve_ui_api_settings,
    _run_in_background,
    _run_in_foreground,
)
from prefect.context import SettingsContext, get_settings_context
from prefect.server.api.server import create_ui_app
from prefect.settings import (
    PREFECT_API_DATABASE_CONNECTION_URL,
    PREFECT_API_URL,
    PREFECT_HOME,
    PREFECT_MESSAGING_BROKER,
    PREFECT_MESSAGING_CACHE,
    PREFECT_PROFILES_PATH,
    PREFECT_SERVER_API_BASE_PATH,
    PREFECT_SERVER_CONCURRENCY_LEASE_STORAGE,
    PREFECT_SERVER_EVENTS_CAUSAL_ORDERING,
    PREFECT_SERVER_UI_API_URL,
    PREFECT_UI_API_URL,
    PREFECT_UI_STATIC_DIRECTORY,
    Profile,
    ProfilesCollection,
    Settings,
    get_current_settings,
    load_profiles,
    save_profiles,
    temporary_settings,
)
from prefect.testing.cli import invoke_and_assert
from prefect.utilities.asyncutils import run_sync_in_worker_thread
from prefect.utilities.processutils import open_process

pytestmark = pytest.mark.clear_db

POLL_INTERVAL = 0.5
STARTUP_TIMEOUT = 30
SHUTDOWN_TIMEOUT = 20


async def wait_for_server(api_url: str, timeout: float | None = None) -> None:
    timeout = timeout or STARTUP_TIMEOUT
    async with httpx.AsyncClient() as client:
        with anyio.move_on_after(timeout):
            response = None
            while True:
                try:
                    response = await client.get(api_url + "/health")
                except httpx.ConnectError:
                    pass
                else:
                    if response.status_code == 200:
                        await anyio.sleep(1)  # extra sleep for less flakiness
                        break
                await anyio.sleep(POLL_INTERVAL)
        if response:
            response.raise_for_status()
        if not response:
            raise RuntimeError(
                f"Timed out after {timeout}s while attempting to connect to hosted test server at {api_url}."
            )


@contextlib.asynccontextmanager
async def start_server_process(
    port: int,
    host: str = "127.0.0.1",
) -> AsyncIterator[Process]:
    """
    Runs an instance of the server. Uses the same database as the rest of the tests.

    Args:
        port: The port to bind the server to. Use an OS-assigned port (e.g. the
            `unused_tcp_port` fixture) so that concurrent xdist workers don't race
            for the same port; otherwise a test can end up talking to another
            worker's server while its own process exits with a bind error.
        host: The host address to bind the server to. Defaults to 127.0.0.1.

    Yields:
        The anyio Process.
    """

    out = tempfile.TemporaryFile()  # capture output for test assertions

    # Will connect to the same database as normal test clients
    async with open_process(
        command=[
            "prefect",
            "server",
            "start",
            "--host",
            host,
            "--port",
            str(port),
            "--log-level",
            "INFO",
        ],
        stdout=out,
        stderr=out,
        env={**os.environ, **get_current_settings().to_environment_variables()},
    ) as process:
        process.out = out
        # format IPv6 addresses with brackets for URL
        url_host = f"[{host}]" if ":" in host else host
        api_url = f"http://{url_host}:{port}/api"
        await wait_for_server(api_url)
        yield process

    out.close()


async def fetch_pid(client, api_url):
    r = await client.get(api_url + "/pid")
    return r.json()["pid"]


class TestMultipleWorkerServer:
    def test_number_of_workers(self) -> None:
        """Test that workers parameter is properly validated"""
        invoke_and_assert(
            command=["server", "start", "--workers", "0"],
            expected_output_contains="Number of workers must be >= 1",
            expected_code=1,
        )

    @pytest.mark.parametrize(
        ["connection_url", "expected_output_contains"],
        [
            (
                "sqlite+aiosqlite:///test.db",
                "Multi-worker mode (--workers > 1) is not supported with SQLite database.",
            ),
            (
                "invalid://connection/string",
                "Unable to validate database configuration",
            ),
        ],
    )
    def test_database_validation(
        self, connection_url: str, expected_output_contains: str
    ) -> None:
        """Test database validation"""
        with temporary_settings({PREFECT_API_DATABASE_CONNECTION_URL: connection_url}):
            invoke_and_assert(
                command=["server", "start", "--workers", "2"],
                expected_output_contains=expected_output_contains,
                expected_code=1,
            )

    def test_memory_messaging_cache_not_supported(self):
        """Test that in-memory messaging cache is not supported with multiple workers"""
        with temporary_settings(
            {
                PREFECT_API_DATABASE_CONNECTION_URL: "postgresql+asyncpg://user:pass@localhost:5432/prefect",
                PREFECT_MESSAGING_CACHE: "prefect.server.utilities.messaging.memory",
                PREFECT_MESSAGING_BROKER: "prefect.server.utilities.messaging.memory",
                PREFECT_SERVER_EVENTS_CAUSAL_ORDERING: "prefect.server.events.ordering.memory",
                PREFECT_SERVER_CONCURRENCY_LEASE_STORAGE: "prefect.server.concurrency.lease_storage.memory",
            }
        ):
            invoke_and_assert(
                command=[
                    "server",
                    "start",
                    "--workers",
                    "2",
                    "--no-services",
                ],
                expected_output_contains="Multi-worker mode (--workers > 1) requires Redis for messaging and lease storage.",
                expected_code=1,
            )

    async def test_multi_worker_in_background(
        self,
        unused_tcp_port: int,
        monkeypatch: pytest.MonkeyPatch,
    ):
        """Test starting the server with multiple workers in the background."""
        # Patch at the canonical location (for cyclopts, which imports inside
        # the function body) and at the typer module namespace (which captured
        # the reference at import time).
        from unittest.mock import MagicMock

        mock_validate = MagicMock()
        monkeypatch.setattr(
            "prefect.cli._server_utils._validate_multi_worker", mock_validate
        )

        # Disable migrations and block registration to avoid race conditions
        # when multiple workers start concurrently. Each worker would try to
        # run migrations/block registration at the same time, causing database
        # deadlocks and race conditions.
        monkeypatch.setenv("PREFECT_API_DATABASE_MIGRATE_ON_START", "false")
        monkeypatch.setenv("PREFECT_API_BLOCKS_REGISTER_ON_START", "false")

        try:
            await run_sync_in_worker_thread(
                invoke_and_assert,
                command=[
                    "server",
                    "start",
                    "--port",
                    str(unused_tcp_port),
                    "--workers",
                    "2",
                    "--no-services",
                    "--background",
                ],
                expected_output_contains="Starting server with 2 worker processes.",
                expected_code=0,
            )

            api_url = f"http://127.0.0.1:{unused_tcp_port}/api"
            # Multi-worker servers take longer to start, use 60s timeout
            # to reduce flakiness in CI environments
            try:
                await wait_for_server(api_url, timeout=60)
            except RuntimeError as e:
                # If server fails to start, try to get the logs for debugging
                pid_file = PREFECT_HOME.value() / SERVER_PID_FILE_NAME
                if pid_file.exists():
                    raise RuntimeError(
                        f"{e}\nServer PID file exists at {pid_file}, but server is not responding."
                    ) from e
                else:
                    raise RuntimeError(
                        f"{e}\nServer PID file does not exist at {pid_file}. Server may have failed to start."
                    ) from e

            if os.getenv("GITHUB_ACTIONS"):
                await anyio.sleep(
                    5
                )  # Give workers extra time to start up in CI environments

            pids = set()
            for _ in range(10):
                async with httpx.AsyncClient() as client:
                    tasks = [fetch_pid(client, api_url) for _ in range(100)]
                    results = await asyncio.gather(*tasks)

                pids.update(results)
                if len(pids) == 2:
                    break

                await anyio.sleep(1)  # Wait a bit more before retrying

            assert len(pids) == 2, f"Expected 2 worker PIDs but got {len(pids)}: {pids}"
            assert mock_validate.called

        finally:
            await run_sync_in_worker_thread(
                invoke_and_assert,
                command=["server", "stop"],
                expected_output_contains="Server stopped!",
                expected_code=0,
            )


class TestBackgroundServer:
    def test_start_and_stop_background_server(self, unused_tcp_port: int):
        invoke_and_assert(
            command=[
                "server",
                "start",
                "--port",
                str(unused_tcp_port),
                "--background",
            ],
            expected_output_contains="The Prefect server is running in the background.",
            expected_code=0,
        )

        pid_file = PREFECT_HOME.value() / "server.pid"
        assert pid_file.exists(), "Server PID file does not exist"

        invoke_and_assert(
            command=[
                "server",
                "stop",
            ],
            expected_output_contains="Server stopped!",
            expected_code=0,
        )

        assert not (PREFECT_HOME.value() / "server.pid").exists(), (
            "Server PID file exists"
        )

    def test_start_duplicate_background_server(
        self, unused_tcp_port_factory: Callable[[], int]
    ):
        port_1 = unused_tcp_port_factory()
        invoke_and_assert(
            command=[
                "server",
                "start",
                "--port",
                str(port_1),
                "--background",
            ],
            expected_output_contains="The Prefect server is running in the background.",
            expected_code=0,
        )

        port_2 = unused_tcp_port_factory()
        invoke_and_assert(
            command=[
                "server",
                "start",
                "--port",
                str(port_2),
                "--background",
            ],
            expected_output_contains="A server is already running in the background.",
            expected_code=1,
        )

        invoke_and_assert(
            command=[
                "server",
                "stop",
            ],
            expected_output_contains="Server stopped!",
            expected_code=0,
        )

    def test_start_port_in_use(self, unused_tcp_port: int):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            s.bind(("127.0.0.1", unused_tcp_port))
            invoke_and_assert(
                command=[
                    "server",
                    "start",
                    "--port",
                    str(unused_tcp_port),
                    "--background",
                ],
                expected_output_contains=f"Port {unused_tcp_port} is already in use.",
                expected_code=1,
            )

    @pytest.fixture
    def stale_pid_file(self) -> Iterator[Path]:
        # PREFECT_HOME is shared by every test in this session, so the file must
        # not outlive this test or later tests will see a phantom server
        pid_file = PREFECT_HOME.value() / SERVER_PID_FILE_NAME
        pid_file.write_text("99999")
        try:
            yield pid_file
        finally:
            pid_file.unlink(missing_ok=True)

    def test_start_port_in_use_by_background_server(
        self, unused_tcp_port: int, stale_pid_file: Path
    ):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            s.bind(("127.0.0.1", unused_tcp_port))

            invoke_and_assert(
                command=[
                    "server",
                    "start",
                    "--port",
                    str(unused_tcp_port),
                    "--background",
                ],
                expected_output_contains=f"A background server process is already running on port {unused_tcp_port}.",
                expected_code=1,
            )

    def test_stop_stale_pid_file(self, unused_tcp_port: int, stale_pid_file: Path):
        invoke_and_assert(
            command=[
                "server",
                "stop",
            ],
            expected_output_contains="Cleaning up stale PID file.",
            expected_output_does_not_contain="Server stopped!",
            expected_code=0,
        )

        assert not (PREFECT_HOME.value() / "server.pid").exists(), (
            "Server PID file exists"
        )

    @pytest.mark.parametrize("contents", ["", "not-a-pid"])
    def test_stop_invalid_pid_file_keeps_pid_file(self, contents: str):
        pid_file = PREFECT_HOME.value() / SERVER_PID_FILE_NAME
        pid_file.write_text(contents)
        try:
            invoke_and_assert(
                command=["server", "stop"],
                expected_output_contains="does not contain a valid PID",
                expected_output_does_not_contain="Server stopped!",
                expected_code=1,
            )
            assert pid_file.read_text() == contents
        finally:
            pid_file.unlink(missing_ok=True)

    def test_stop_unreadable_pid_file_keeps_pid_file_and_server(
        self, unused_tcp_port: int, monkeypatch: pytest.MonkeyPatch
    ):
        invoke_and_assert(
            command=[
                "server",
                "start",
                "--port",
                str(unused_tcp_port),
                "--background",
            ],
            expected_output_contains="The Prefect server is running in the background.",
            expected_code=0,
        )
        pid_file = PREFECT_HOME.value() / SERVER_PID_FILE_NAME
        pid = int(pid_file.read_text())
        try:
            original_read_text = Path.read_text

            def read_text(self: Path, *args: object, **kwargs: object) -> str:
                if self == pid_file:
                    raise PermissionError(errno.EACCES, "Permission denied")
                return original_read_text(self, *args, **kwargs)

            with monkeypatch.context() as m:
                m.setattr(Path, "read_text", read_text)
                invoke_and_assert(
                    command=["server", "stop"],
                    expected_output_contains="Could not read the server PID file",
                    expected_output_does_not_contain="Server stopped!",
                    expected_code=1,
                )

            assert pid_file.read_text() == str(pid)
        finally:
            invoke_and_assert(
                command=["server", "stop"],
                expected_output_contains="Server stopped!",
                expected_code=0,
            )


@pytest.mark.service("process")
class TestUvicornSignalForwarding:
    @pytest.mark.skipif(
        sys.platform == "win32",
        reason="SIGTERM is only used in non-Windows environments",
    )
    async def test_sigint_shutsdown_cleanly(self, unused_tcp_port: int):
        async with start_server_process(unused_tcp_port) as server_process:
            server_process.send_signal(signal.SIGINT)
            with anyio.fail_after(SHUTDOWN_TIMEOUT):
                exit_code = await server_process.wait()

            assert exit_code == 0, (
                "After one sigint, the process should exit successfully"
            )

            server_process.out.seek(0)
            out = server_process.out.read().decode()

            assert "Application shutdown complete." in out, (
                "When sending a SIGINT, the application should shutdown cleanly. "
                f"Output:\n{out}"
            )

    @pytest.mark.skipif(
        sys.platform == "win32",
        reason="SIGTERM is only used in non-Windows environments",
    )
    async def test_sigterm_shutsdown_cleanly(self, unused_tcp_port: int):
        async with start_server_process(unused_tcp_port) as server_process:
            server_process.send_signal(signal.SIGTERM)
            with anyio.fail_after(SHUTDOWN_TIMEOUT):
                exit_code = await server_process.wait()

            assert exit_code == -signal.SIGTERM, (
                "After a sigterm, the server process should indicate it was terminated"
            )

            server_process.out.seek(0)
            out = server_process.out.read().decode()

            assert "Application shutdown complete." in out, (
                "When sending a SIGTERM, the application should shutdown cleanly. "
                f"Output:\n{out}"
            )

    @pytest.mark.skipif(
        sys.platform != "win32",
        reason="CTRL_BREAK_EVENT is only defined in Windows",
    )
    async def test_ctrl_break_shutsdown_cleanly(self, unused_tcp_port: int):
        async with start_server_process(unused_tcp_port) as server_process:
            server_process.send_signal(signal.SIGINT)
            with anyio.fail_after(SHUTDOWN_TIMEOUT):
                exit_code = await server_process.wait()

            assert exit_code == 0, (
                "After a ctrl-break, the process should exit successfully"
            )

            server_process.out.seek(0)
            out = server_process.out.read().decode()

            assert "Sending CTRL_BREAK_EVENT" in out, (
                "When sending a SIGINT, the main process should send a"
                f" CTRL_BREAK_EVENT to the uvicorn subprocess. Output:\n{out}"
            )


@pytest.mark.service("process")
class TestIPv6Support:
    """Tests for IPv6 address support in server start."""

    @pytest.mark.skipif(
        sys.platform == "win32",
        reason="SIGTERM is only used in non-Windows environments",
    )
    async def test_server_starts_with_ipv6_host(self, unused_tcp_port: int):
        """Test that the server can start and respond on an IPv6 address.

        Regression test for https://github.com/PrefectHQ/prefect/issues/20343
        """
        async with start_server_process(unused_tcp_port, host="::1") as server_process:
            server_process.send_signal(signal.SIGTERM)
            with anyio.fail_after(SHUTDOWN_TIMEOUT):
                await server_process.wait()

            server_process.out.seek(0)
            out = server_process.out.read().decode()

            assert "Uvicorn running on" in out, (
                f"Server should have started successfully. Output:\n{out}"
            )
            assert "Invalid host" not in out, (
                f"Server should not reject IPv6 address. Output:\n{out}"
            )


class TestPrestartCheck:
    @pytest.fixture(autouse=True)
    def interactive_console(self, monkeypatch: pytest.MonkeyPatch):
        monkeypatch.setattr("prefect.cli._app.is_interactive", lambda: True)

        # `readchar` does not like the fake stdin provided by typer isolation so we provide
        # a version that does not require a fd to be attached
        def readchar():
            sys.stdin.flush()
            position = sys.stdin.tell()
            if not sys.stdin.read():
                print("TEST ERROR: CLI is attempting to read input but stdin is empty.")
                raise SystemExit(-2)
            else:
                sys.stdin.seek(position)
            return sys.stdin.read(1)

        monkeypatch.setattr("readchar._posix_read.readchar", readchar)

    @pytest.fixture(autouse=True)
    def temporary_profiles_path(self, tmp_path: Path):
        path = tmp_path / "profiles.toml"
        with temporary_settings({PREFECT_PROFILES_PATH: path}):
            save_profiles(
                profiles=ProfilesCollection(profiles=[get_settings_context().profile])
            )
            yield path

    @pytest.fixture
    def stop_server(self):
        yield
        invoke_and_assert(
            command=[
                "server",
                "stop",
            ],
            expected_output_contains="Server stopped!",
            expected_code=0,
        )

    @pytest.mark.usefixtures("stop_server")
    def test_switch_to_local_profile_by_default(self):
        invoke_and_assert(
            command=[
                "server",
                "start",
                "--background",
            ],
            expected_output_contains="Switched to profile 'local'",
            expected_code=0,
        )

        profiles = load_profiles()
        assert profiles.active_name == "local"

    @pytest.mark.usefixtures("stop_server")
    def test_choose_when_multiple_profiles_have_same_api_url(self):
        save_profiles(
            profiles=ProfilesCollection(
                profiles=[
                    Profile(
                        name="local-server",
                        settings={PREFECT_API_URL: "http://127.0.0.1:4200/api"},
                    ),
                    Profile(
                        name="local",
                        settings={PREFECT_API_URL: "http://127.0.0.1:4200/api"},
                    ),
                    get_settings_context().profile,
                ]
            )
        )

        invoke_and_assert(
            command=[
                "server",
                "start",
                "--background",
            ],
            expected_output_contains="Switched to profile 'local'",
            expected_code=0,
            user_input=readchar.key.ENTER,
        )

        profiles = load_profiles()
        assert profiles.active_name == "local"


class TestHostValidation:
    def test_start_invalid_host(self):
        """Test that providing an invalid host returns a clear error message.

        this is a regression test for https://github.com/PrefectHQ/prefect/issues/16950
        """
        invoke_and_assert(
            command=[
                "server",
                "start",
                "--host",
                "foo",
            ],
            expected_output_contains="Invalid host 'foo'. Please specify a valid hostname or IP address.",
            expected_code=1,
        )

    @pytest.mark.parametrize(
        "host",
        [
            "127.0.0.1",
            "0.0.0.0",
            "::",
            "::1",
        ],
    )
    def test_host_validation_accepts_valid_addresses(
        self, host: str, unused_tcp_port: int
    ):
        """Test that both IPv4 and IPv6 addresses are accepted as valid hosts.

        Regression test for https://github.com/PrefectHQ/prefect/issues/20343
        which reported that IPv6 addresses like '::' were rejected.

        This test verifies the socket binding check works for both address families
        without starting the full server (to avoid unrelated startup issues).
        """
        # this mimics the socket check in src/prefect/cli/server.py
        info = socket.getaddrinfo(
            host, unused_tcp_port, socket.AF_UNSPEC, socket.SOCK_STREAM
        )
        family, socktype, proto, canonname, sockaddr = info[0]
        with socket.socket(family, socktype, proto) as s:
            s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            s.bind(sockaddr)
        # if we get here without socket.gaierror, the host was accepted


class TestAnalyticsEnvVar:
    """Regression test for https://github.com/PrefectHQ/prefect/issues/21314

    PREFECT_SERVER_ANALYTICS_ENABLED=false was not respected after the cyclopts
    CLI migration because the analytics parameter was hardcoded to True instead
    of reading from the setting.
    """

    def test_analytics_env_var_respected(self, monkeypatch: pytest.MonkeyPatch):
        """When PREFECT_SERVER_ANALYTICS_ENABLED=false is set and no explicit
        --analytics-on/--analytics-off flag is passed, the server_settings dict
        should contain 'False'."""
        from unittest.mock import MagicMock

        monkeypatch.setenv("PREFECT_SERVER_ANALYTICS_ENABLED", "false")

        mock_foreground = MagicMock()
        monkeypatch.setattr(
            "prefect.cli._server_utils._run_in_foreground", mock_foreground
        )
        # Also mock prestart_check to avoid interactive prompts
        monkeypatch.setattr("prefect.cli._server_utils.prestart_check", MagicMock())
        monkeypatch.setattr("prefect.cli._app.is_interactive", lambda: False)

        invoke_and_assert(
            command=["server", "start"],
            expected_code=0,
        )

        assert mock_foreground.called
        server_settings = mock_foreground.call_args[0][1]
        assert server_settings["PREFECT_SERVER_ANALYTICS_ENABLED"] == "False"

    def test_analytics_on_flag_overrides_env_var(self, monkeypatch: pytest.MonkeyPatch):
        """When --analytics-on is passed, it should override the env var."""
        from unittest.mock import MagicMock

        monkeypatch.setenv("PREFECT_SERVER_ANALYTICS_ENABLED", "false")

        mock_foreground = MagicMock()
        monkeypatch.setattr(
            "prefect.cli._server_utils._run_in_foreground", mock_foreground
        )
        monkeypatch.setattr("prefect.cli._server_utils.prestart_check", MagicMock())
        monkeypatch.setattr("prefect.cli._app.is_interactive", lambda: False)

        invoke_and_assert(
            command=["server", "start", "--analytics-on"],
            expected_code=0,
        )

        assert mock_foreground.called
        server_settings = mock_foreground.call_args[0][1]
        assert server_settings["PREFECT_SERVER_ANALYTICS_ENABLED"] == "True"

    def test_analytics_off_flag_overrides_default(
        self, monkeypatch: pytest.MonkeyPatch
    ):
        """When --analytics-off is passed, analytics should be disabled."""
        from unittest.mock import MagicMock

        mock_foreground = MagicMock()
        monkeypatch.setattr(
            "prefect.cli._server_utils._run_in_foreground", mock_foreground
        )
        monkeypatch.setattr("prefect.cli._server_utils.prestart_check", MagicMock())
        monkeypatch.setattr("prefect.cli._app.is_interactive", lambda: False)

        invoke_and_assert(
            command=["server", "start", "--analytics-off"],
            expected_code=0,
        )

        assert mock_foreground.called
        server_settings = mock_foreground.call_args[0][1]
        assert server_settings["PREFECT_SERVER_ANALYTICS_ENABLED"] == "False"


class TestWebsocketPingSettings:
    def test_default_values(self, monkeypatch: pytest.MonkeyPatch):
        mock_fg = MagicMock()
        monkeypatch.setattr("prefect.cli._server_utils._run_in_foreground", mock_fg)
        monkeypatch.setattr("prefect.cli._server_utils.prestart_check", MagicMock())
        monkeypatch.setattr("prefect.cli._app.is_interactive", lambda: False)

        invoke_and_assert(command=["server", "start"], expected_code=0)

        kwargs = mock_fg.call_args.kwargs
        assert kwargs["ws_ping_interval"] == 20.0
        assert kwargs["ws_ping_timeout"] == 20.0

    def test_custom_values(self, monkeypatch: pytest.MonkeyPatch):
        mock_fg = MagicMock()
        monkeypatch.setattr("prefect.cli._server_utils._run_in_foreground", mock_fg)
        monkeypatch.setattr("prefect.cli._server_utils.prestart_check", MagicMock())
        monkeypatch.setattr("prefect.cli._app.is_interactive", lambda: False)

        with temporary_settings(
            {
                "server.api.websocket_ping_interval": 60.0,
                "server.api.websocket_ping_timeout": 45.0,
            }
        ):
            invoke_and_assert(command=["server", "start"], expected_code=0)

        kwargs = mock_fg.call_args.kwargs
        assert kwargs["ws_ping_interval"] == 60.0
        assert kwargs["ws_ping_timeout"] == 45.0

    def test_foreground_passes_defaults_to_uvicorn(
        self, monkeypatch: pytest.MonkeyPatch
    ):
        mock_uvicorn_run = MagicMock()
        monkeypatch.setattr("prefect.cli._server_utils.uvicorn.run", mock_uvicorn_run)

        from prefect.cli._server_utils import _run_in_foreground

        console = MagicMock()
        _run_in_foreground(
            console,
            {"PREFECT_SERVER_LOGGING_LEVEL": "info"},
            "127.0.0.1",
            4200,
            5,
            False,
            1,
        )

        kwargs = mock_uvicorn_run.call_args.kwargs
        assert kwargs["ws_ping_interval"] == 20.0
        assert kwargs["ws_ping_timeout"] == 20.0

    def test_foreground_passes_custom_values_to_uvicorn(
        self, monkeypatch: pytest.MonkeyPatch
    ):
        mock_uvicorn_run = MagicMock()
        monkeypatch.setattr("prefect.cli._server_utils.uvicorn.run", mock_uvicorn_run)

        from prefect.cli._server_utils import _run_in_foreground

        console = MagicMock()
        _run_in_foreground(
            console,
            {"PREFECT_SERVER_LOGGING_LEVEL": "info"},
            "127.0.0.1",
            4200,
            5,
            False,
            1,
            ws_ping_interval=60.0,
            ws_ping_timeout=45.0,
        )

        kwargs = mock_uvicorn_run.call_args.kwargs
        assert kwargs["ws_ping_interval"] == 60.0
        assert kwargs["ws_ping_timeout"] == 45.0

    def test_background_includes_default_ws_ping_args(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ):
        mock_popen = MagicMock()
        monkeypatch.setattr("prefect.cli._server_utils.subprocess.Popen", mock_popen)

        from prefect.cli._server_utils import _run_in_background

        console = MagicMock()
        pid_file = tmp_path / "server.pid"
        _run_in_background(
            console,
            pid_file,
            {},
            "127.0.0.1",
            4200,
            5,
            False,
            1,
        )

        command = mock_popen.call_args[0][0]
        assert "--ws-ping-interval" in command
        assert "--ws-ping-timeout" in command
        idx_interval = command.index("--ws-ping-interval")
        idx_timeout = command.index("--ws-ping-timeout")
        assert command[idx_interval + 1] == "20.0"
        assert command[idx_timeout + 1] == "20.0"

    def test_background_includes_custom_ws_ping_args(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ):
        mock_popen = MagicMock()
        monkeypatch.setattr("prefect.cli._server_utils.subprocess.Popen", mock_popen)

        from prefect.cli._server_utils import _run_in_background

        console = MagicMock()
        pid_file = tmp_path / "server.pid"
        _run_in_background(
            console,
            pid_file,
            {},
            "127.0.0.1",
            4200,
            5,
            False,
            1,
            ws_ping_interval=60.0,
            ws_ping_timeout=45.0,
        )

        command = mock_popen.call_args[0][0]
        idx_interval = command.index("--ws-ping-interval")
        idx_timeout = command.index("--ws-ping-timeout")
        assert command[idx_interval + 1] == "60.0"
        assert command[idx_timeout + 1] == "45.0"


class TestRunInBackground:
    @pytest.fixture
    def spawned(self, monkeypatch: pytest.MonkeyPatch) -> Iterator[list[dict]]:
        """Replace the uvicorn command with a long-running placeholder process."""
        real_popen = subprocess.Popen
        spawned: list[dict] = []

        def fake_popen(command: list[str], **kwargs) -> subprocess.Popen[bytes]:
            process = real_popen(
                [sys.executable, "-c", "import time; time.sleep(60)"], **kwargs
            )
            spawned.append({"process": process, "kwargs": kwargs})
            return process

        monkeypatch.setattr("prefect.cli._server_utils.subprocess.Popen", fake_popen)
        try:
            yield spawned
        finally:
            for entry in spawned:
                if entry["process"].poll() is None:
                    entry["process"].kill()
                entry["process"].wait()

    def _run(self, pid_file: Path) -> None:
        _run_in_background(MagicMock(), pid_file, {}, "127.0.0.1", 4200, 5, False, 1)

    def test_does_not_pipe_output_of_background_server(
        self, tmp_path: Path, spawned: list[dict]
    ):
        pid_file = tmp_path / SERVER_PID_FILE_NAME
        self._run(pid_file)

        (entry,) = spawned
        assert entry["kwargs"]["stdout"] == subprocess.DEVNULL
        assert entry["kwargs"]["stderr"] == subprocess.DEVNULL
        assert entry["process"].stdout is None
        assert entry["process"].stderr is None
        assert entry["process"].poll() is None
        assert pid_file.read_text() == str(entry["process"].pid)

    def test_pid_file_write_failure_stops_server_and_removes_pid_file(
        self, tmp_path: Path, spawned: list[dict], monkeypatch: pytest.MonkeyPatch
    ):
        pid_file = tmp_path / SERVER_PID_FILE_NAME
        pid_file.touch(mode=0o600, exist_ok=False)

        def fail_write_text(self: Path, *args, **kwargs) -> int:
            raise OSError(errno.ENOSPC, "No space left on device")

        monkeypatch.setattr(Path, "write_text", fail_write_text)

        with pytest.raises(OSError, match="No space left on device"):
            self._run(pid_file)

        (entry,) = spawned
        assert entry["process"].poll() is not None, "Server process is still running"
        assert not pid_file.exists(), "Server PID file exists"

    def test_spawn_failure_removes_pid_file(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ):
        pid_file = tmp_path / SERVER_PID_FILE_NAME
        pid_file.touch(mode=0o600, exist_ok=False)
        monkeypatch.setattr(
            "prefect.cli._server_utils.subprocess.Popen",
            MagicMock(side_effect=OSError("spawn failed")),
        )

        with pytest.raises(OSError, match="spawn failed"):
            self._run(pid_file)

        assert not pid_file.exists(), "Server PID file exists"


class TestFormatHostForUrl:
    """Tests for _format_host_for_url helper function."""

    @pytest.mark.parametrize(
        "host,expected",
        [
            ("127.0.0.1", "127.0.0.1"),
            ("0.0.0.0", "0.0.0.0"),
            ("::", "[::]"),
            ("::1", "[::1]"),
            ("2001:db8::1", "[2001:db8::1]"),
            ("localhost", "localhost"),
            ("example.com", "example.com"),
        ],
    )
    def test_format_host_for_url(self, host: str, expected: str):
        """Test that IPv6 addresses are wrapped in brackets for URL use.

        Regression test for https://github.com/PrefectHQ/prefect/issues/20343
        """
        assert _format_host_for_url(host) == expected


class TestUIApiUrlSettings:
    """Regression tests for https://github.com/PrefectHQ/prefect/issues/18764
    and https://github.com/PrefectHQ/prefect/issues/15902."""

    @pytest.fixture
    def server_runners(self, monkeypatch: pytest.MonkeyPatch) -> dict[str, MagicMock]:
        mock_fg = MagicMock()
        mock_bg = MagicMock()
        monkeypatch.setattr("prefect.cli._server_utils._run_in_foreground", mock_fg)
        monkeypatch.setattr("prefect.cli._server_utils._run_in_background", mock_bg)
        monkeypatch.setattr("prefect.cli._server_utils.prestart_check", MagicMock())
        monkeypatch.setattr("prefect.cli._app.is_interactive", lambda: False)
        return {"foreground": mock_fg, "background": mock_bg}

    def test_sets_ui_api_url_for_local_server_with_cloud_profile(
        self,
        unused_tcp_port: int,
        server_runners: dict[str, MagicMock],
    ):
        api_url = "https://api.prefect.cloud/api/accounts/abc/workspaces/def"
        with temporary_settings({PREFECT_API_URL: api_url}):
            invoke_and_assert(
                command=["server", "start", "--port", str(unused_tcp_port)],
                expected_code=0,
            )

        mock_fg = server_runners["foreground"]
        assert mock_fg.called
        server_settings = mock_fg.call_args[0][1]
        expected_url = f"http://127.0.0.1:{unused_tcp_port}/api"
        assert server_settings["PREFECT_SERVER_UI_API_URL"] == expected_url

        # Confirm server runtime settings override the active profile's API URL
        with (
            temporary_settings({PREFECT_API_URL: api_url}),
            temporary_settings(
                {
                    PREFECT_SERVER_UI_API_URL: server_settings[
                        "PREFECT_SERVER_UI_API_URL"
                    ]
                }
            ),
        ):
            assert PREFECT_UI_API_URL.value() == expected_url

    def test_sets_local_ui_api_url_for_non_cloud_profile(
        self,
        tmp_path: Path,
        unused_tcp_port: int,
        server_runners: dict[str, MagicMock],
        monkeypatch: pytest.MonkeyPatch,
    ):
        monkeypatch.chdir(tmp_path)
        monkeypatch.delenv("PREFECT_API_URL", raising=False)
        api_url = "https://k8s-prefect.example.com/api"
        with SettingsContext(
            profile=Profile(name="k8s", settings={PREFECT_API_URL: api_url}),
            settings=get_current_settings().copy_with_update(
                updates={PREFECT_API_URL: api_url}
            ),
        ):
            invoke_and_assert(
                command=["server", "start", "--port", str(unused_tcp_port)],
                expected_code=0,
            )

        mock_fg = server_runners["foreground"]
        assert mock_fg.called
        server_settings = mock_fg.call_args[0][1]
        expected_local_url = f"http://127.0.0.1:{unused_tcp_port}/api"
        assert "PREFECT_SERVER_UI_API_URL" not in server_settings
        assert server_settings["PREFECT__SERVER_LOCAL_UI_API_URL"] == expected_local_url

        # Configured API URL stays intact; direct local browser requests use the local server,
        # while requests without local origin/referer evidence fail closed to api_url
        monkeypatch.setenv("PREFECT__SERVER_LOCAL_UI_API_URL", expected_local_url)
        with temporary_settings({PREFECT_API_URL: api_url}):
            assert PREFECT_UI_API_URL.value() == api_url
            ui_app = create_ui_app(ephemeral=True)
            client = TestClient(ui_app, base_url=f"http://127.0.0.1:{unused_tcp_port}")
            response = client.get(
                "/ui-settings",
                headers={"Referer": f"http://127.0.0.1:{unused_tcp_port}/"},
            )
            response.raise_for_status()
            assert response.json()["api_url"] == expected_local_url

    @pytest.mark.parametrize(
        ("base_url_template", "headers"),
        [
            # Unknown provenance (e.g. bare reverse proxy rewriting Host to 127.0.0.1 with
            # Referrer-Policy: no-referrer and no forwarding headers) must fail closed
            ("http://127.0.0.1:{port}", {}),
            ("http://localhost:{port}", {}),
            # Split-origin dashboard with standard Host forwarding (even with a loopback Referer)
            (
                "http://dashboard.example.com",
                {"Referer": "http://127.0.0.1:{port}/"},
            ),
            (
                "https://dashboard.example.com",
                {"Referer": "http://127.0.0.1:{port}/"},
            ),
            # Mismatched loopback Host port (e.g. proxy or SSH tunnel; matching Referer isolates Host guard)
            (
                "http://localhost:{other_port}",
                {"Referer": "http://127.0.0.1:{port}/"},
            ),
            ("http://localhost", {"Referer": "http://127.0.0.1:{port}/"}),
            # Bare local/SSH-tunneled proxy rewriting Host to 127.0.0.1:{port} while same-origin Referer has proxy port
            (
                "http://127.0.0.1:{port}",
                {"Referer": "http://127.0.0.1:{other_port}/"},
            ),
            ("http://127.0.0.1:{port}", {"Referer": "http://localhost/"}),
            # Any proxy forwarding header is rejected (even with a matching loopback Referer)
            (
                "http://127.0.0.1:{port}",
                {
                    "Referer": "http://127.0.0.1:{port}/",
                    "X-Forwarded-Host": "dashboard.example.com",
                },
            ),
            (
                "http://127.0.0.1:{port}",
                {
                    "Referer": "http://127.0.0.1:{port}/",
                    "X-Forwarded-Host": "localhost:{port}",
                },
            ),
            (
                "http://127.0.0.1:{port}",
                {"Referer": "http://127.0.0.1:{port}/", "X-Forwarded-Host": ""},
            ),
            (
                "http://127.0.0.1:{port}",
                {"Referer": "http://127.0.0.1:{port}/", "X-Forwarded-Proto": "https"},
            ),
            (
                "http://127.0.0.1:{port}",
                {"Referer": "http://127.0.0.1:{port}/", "X-Forwarded-Proto": "http"},
            ),
            (
                "http://127.0.0.1:{port}",
                {"Referer": "http://127.0.0.1:{port}/", "X-Forwarded-Scheme": "https"},
            ),
            (
                "http://127.0.0.1:{port}",
                {"Referer": "http://127.0.0.1:{port}/", "X-Forwarded-Port": "443"},
            ),
            (
                "http://127.0.0.1:{port}",
                {
                    "Referer": "http://127.0.0.1:{port}/",
                    "X-Forwarded-For": "203.0.113.10",
                },
            ),
            (
                "http://127.0.0.1:{port}",
                {"Referer": "http://127.0.0.1:{port}/", "X-Forwarded-For": "127.0.0.1"},
            ),
            (
                "http://127.0.0.1:{port}",
                {"Referer": "http://127.0.0.1:{port}/", "X-Real-IP": "203.0.113.10"},
            ),
            (
                "http://127.0.0.1:{port}",
                {"Referer": "http://127.0.0.1:{port}/", "X-Real-IP": "127.0.0.1"},
            ),
            (
                "http://127.0.0.1:{port}",
                {
                    "Referer": "http://127.0.0.1:{port}/",
                    "Forwarded": "proto=https;host=dashboard.example.com",
                },
            ),
            (
                "http://127.0.0.1:{port}",
                {"Referer": "http://127.0.0.1:{port}/", "Forwarded": "by=_hidden"},
            ),
            (
                "http://127.0.0.1:{port}",
                {
                    "Referer": "http://127.0.0.1:{port}/",
                    "Forwarded": "for=127.0.0.1;proto=http;host=localhost:{port}",
                },
            ),
            # Bare reverse proxy (e.g. Nginx without proxy_set_header Host) where browser sends Referer
            (
                "http://127.0.0.1:{port}",
                {"Referer": "https://dashboard.example.com/v2/"},
            ),
            (
                "http://127.0.0.1:{port}",
                {"Referer": "http://dashboard.example.com/v2/"},
            ),
            # Cross-origin or opaque Origin headers
            (
                "http://127.0.0.1:{port}",
                {"Origin": "https://dashboard.example.com"},
            ),
            (
                "http://127.0.0.1:{port}",
                {"Origin": "http://dashboard.example.com"},
            ),
            ("http://127.0.0.1:{port}", {"Origin": "null"}),
            ("http://127.0.0.1:{port}", {"Origin": "https://localhost:{port}"}),
            # HTTPS directly or malformed Host headers fail closed
            (
                "https://localhost:{port}",
                {"Referer": "http://localhost:{port}/"},
            ),
            (
                "http://127.0.0.1:{port}",
                {
                    "Host": "localhost/health?",
                    "Referer": "http://127.0.0.1:{port}/",
                },
            ),
            (
                "http://127.0.0.1:{port}",
                {
                    "Host": "user@localhost:{port}",
                    "Referer": "http://127.0.0.1:{port}/",
                },
            ),
        ],
    )
    def test_preserves_profile_api_url_for_split_origin_dashboard(
        self,
        base_url_template: str,
        headers: dict[str, str],
        tmp_path: Path,
        unused_tcp_port: int,
        server_runners: dict[str, MagicMock],
        monkeypatch: pytest.MonkeyPatch,
    ):
        """Serving the UI at https://dashboard.example.com with https://api.example.com/api
        in the active profile must keep pointing the UI at https://api.example.com/api."""
        monkeypatch.chdir(tmp_path)
        monkeypatch.delenv("PREFECT_API_URL", raising=False)
        api_url = "https://api.example.com/api"
        with SettingsContext(
            profile=Profile(name="split-origin", settings={PREFECT_API_URL: api_url}),
            settings=get_current_settings().copy_with_update(
                updates={PREFECT_API_URL: api_url}
            ),
        ):
            invoke_and_assert(
                command=["server", "start", "--port", str(unused_tcp_port)],
                expected_code=0,
            )

        server_settings = server_runners["foreground"].call_args[0][1]
        assert "PREFECT_SERVER_UI_API_URL" not in server_settings
        local_url = server_settings["PREFECT__SERVER_LOCAL_UI_API_URL"]
        assert local_url == f"http://127.0.0.1:{unused_tcp_port}/api"

        other_port = (
            unused_tcp_port + 1 if unused_tcp_port < 65535 else unused_tcp_port - 1
        )
        fmt = {"port": unused_tcp_port, "other_port": other_port}
        base_url = base_url_template.format(**fmt)
        formatted_headers = {k: v.format(**fmt) for k, v in headers.items()}

        monkeypatch.setenv("PREFECT__SERVER_LOCAL_UI_API_URL", local_url)
        with temporary_settings({PREFECT_API_URL: api_url}):
            ui_app = create_ui_app(ephemeral=True)
            client = TestClient(ui_app, base_url=base_url)
            response = client.get("/ui-settings", headers=formatted_headers)
            response.raise_for_status()
            assert response.json()["api_url"] == api_url

    @pytest.mark.parametrize(
        ("base_url_template", "headers"),
        [
            ("http://127.0.0.1:{port}", {"Referer": "http://127.0.0.1:{port}/"}),
            (
                "http://localhost:{port}",
                {"Referer": "http://localhost:{port}/dashboard"},
            ),
            ("http://[::1]:{port}", {"Referer": "http://[::1]:{port}/"}),
            ("http://127.0.0.1:{port}", {"Origin": "http://localhost:5173"}),
            (
                "http://127.0.0.1:{port}",
                {
                    "Origin": "http://localhost:5173",
                    "Referer": "http://localhost:5173/runs",
                },
            ),
        ],
    )
    def test_uses_local_api_url_for_direct_loopback_requests(
        self,
        base_url_template: str,
        headers: dict[str, str],
        unused_tcp_port: int,
        monkeypatch: pytest.MonkeyPatch,
    ):
        api_url = "https://api.example.com/api"
        local_url = f"http://127.0.0.1:{unused_tcp_port}/api"
        formatted_headers = {
            k: v.format(port=unused_tcp_port) for k, v in headers.items()
        }
        monkeypatch.setenv("PREFECT__SERVER_LOCAL_UI_API_URL", local_url)
        with temporary_settings({PREFECT_API_URL: api_url}):
            ui_app = create_ui_app(ephemeral=True)
            client = TestClient(
                ui_app, base_url=base_url_template.format(port=unused_tcp_port)
            )
            response = client.get("/ui-settings", headers=formatted_headers)
            response.raise_for_status()
            assert response.json()["api_url"] == local_url

    @pytest.mark.parametrize("base_url", ["http://localhost", "http://127.0.0.1:80"])
    def test_uses_local_api_url_for_implicit_port_80_loopback_request(
        self,
        base_url: str,
        monkeypatch: pytest.MonkeyPatch,
    ):
        api_url = "https://api.example.com/api"
        local_url = "http://127.0.0.1/api"
        monkeypatch.setenv("PREFECT__SERVER_LOCAL_UI_API_URL", local_url)
        with temporary_settings({PREFECT_API_URL: api_url}):
            ui_app = create_ui_app(ephemeral=True)
            client = TestClient(ui_app, base_url=base_url)
            response = client.get("/ui-settings", headers={"Referer": f"{base_url}/"})
            response.raise_for_status()
            assert response.json()["api_url"] == local_url

    async def test_remote_peer_client_ip_preserves_configured_api_url(
        self,
        unused_tcp_port: int,
        monkeypatch: pytest.MonkeyPatch,
    ):
        api_url = "https://api.example.com/api"
        local_url = f"http://127.0.0.1:{unused_tcp_port}/api"
        monkeypatch.setenv("PREFECT__SERVER_LOCAL_UI_API_URL", local_url)
        with temporary_settings({PREFECT_API_URL: api_url}):
            ui_app = create_ui_app(ephemeral=True)
            transport = httpx.ASGITransport(app=ui_app, client=("203.0.113.10", 54321))
            async with httpx.AsyncClient(
                transport=transport, base_url=f"http://127.0.0.1:{unused_tcp_port}"
            ) as client:
                response = await client.get(
                    "/ui-settings",
                    headers={"Referer": f"http://127.0.0.1:{unused_tcp_port}/"},
                )
                response.raise_for_status()
                assert response.json()["api_url"] == api_url

    @pytest.mark.parametrize("setting", [PREFECT_SERVER_UI_API_URL, PREFECT_UI_API_URL])
    def test_explicit_ui_api_url_wins_over_local_ui_api_url_env(
        self,
        setting: object,
        unused_tcp_port: int,
        monkeypatch: pytest.MonkeyPatch,
    ):
        explicit_url = "https://explicit.example.com/api"
        monkeypatch.setenv(
            "PREFECT__SERVER_LOCAL_UI_API_URL",
            f"http://127.0.0.1:{unused_tcp_port}/api",
        )
        with temporary_settings(
            {
                PREFECT_API_URL: "https://api.example.com/api",
                setting: explicit_url,
            }
        ):
            ui_app = create_ui_app(ephemeral=True)
            client = TestClient(ui_app, base_url=f"http://127.0.0.1:{unused_tcp_port}")
            response = client.get(
                "/ui-settings",
                headers={"Referer": f"http://127.0.0.1:{unused_tcp_port}/"},
            )
            response.raise_for_status()
            assert response.json()["api_url"] == explicit_url

    def test_non_loopback_non_wildcard_host_preserves_profile_api_url(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ):
        monkeypatch.chdir(tmp_path)
        monkeypatch.delenv("PREFECT_API_URL", raising=False)
        api_url = "https://api.example.com/api"
        with SettingsContext(
            profile=Profile(name="split-origin", settings={PREFECT_API_URL: api_url}),
            settings=get_current_settings().copy_with_update(
                updates={PREFECT_API_URL: api_url}
            ),
        ):
            assert (
                _resolve_ui_api_settings("192.168.1.50", "http://192.168.1.50:4200")
                == {}
            )

    @pytest.mark.parametrize(
        "api_url",
        [
            "https://prefect.example.com/prefect/api",
            "https://proxy.example.com/api?tenant=A",
        ],
    )
    def test_preserves_profile_proxy_path_prefix_and_query(
        self,
        api_url: str,
        tmp_path: Path,
        unused_tcp_port: int,
        server_runners: dict[str, MagicMock],
        monkeypatch: pytest.MonkeyPatch,
    ):
        monkeypatch.chdir(tmp_path)
        monkeypatch.delenv("PREFECT_API_URL", raising=False)
        with SettingsContext(
            profile=Profile(name="proxy", settings={PREFECT_API_URL: api_url}),
            settings=get_current_settings().copy_with_update(
                updates={PREFECT_API_URL: api_url}
            ),
        ):
            invoke_and_assert(
                command=["server", "start", "--port", str(unused_tcp_port)],
                expected_code=0,
            )

        mock_fg = server_runners["foreground"]
        assert mock_fg.called
        server_settings = mock_fg.call_args[0][1]
        assert "PREFECT_SERVER_UI_API_URL" not in server_settings
        assert "PREFECT__SERVER_LOCAL_UI_API_URL" not in server_settings

    @pytest.mark.parametrize("profile_host", ["127.0.0.1", "localhost"])
    def test_preserves_already_local_profile_url_for_v2_dev_ui(
        self,
        profile_host: str,
        tmp_path: Path,
        unused_tcp_port: int,
        server_runners: dict[str, MagicMock],
        monkeypatch: pytest.MonkeyPatch,
    ):
        monkeypatch.chdir(tmp_path)
        monkeypatch.delenv("PREFECT_API_URL", raising=False)
        api_url = f"http://{profile_host}:{unused_tcp_port}/api"
        with SettingsContext(
            profile=Profile(name="local", settings={PREFECT_API_URL: api_url}),
            settings=get_current_settings().copy_with_update(
                updates={PREFECT_API_URL: api_url}
            ),
        ):
            invoke_and_assert(
                command=["server", "start", "--port", str(unused_tcp_port)],
                expected_code=0,
            )

        mock_fg = server_runners["foreground"]
        assert mock_fg.called
        server_settings = mock_fg.call_args[0][1]
        assert "PREFECT_SERVER_UI_API_URL" not in server_settings
        assert "PREFECT__SERVER_LOCAL_UI_API_URL" not in server_settings

    def test_overrides_local_profile_targeting_different_port(
        self,
        tmp_path: Path,
        unused_tcp_port: int,
        server_runners: dict[str, MagicMock],
        monkeypatch: pytest.MonkeyPatch,
    ):
        monkeypatch.chdir(tmp_path)
        monkeypatch.delenv("PREFECT_API_URL", raising=False)
        other_port = (
            unused_tcp_port + 1 if unused_tcp_port < 65535 else unused_tcp_port - 1
        )
        api_url = f"http://127.0.0.1:{other_port}/api"
        with SettingsContext(
            profile=Profile(name="local", settings={PREFECT_API_URL: api_url}),
            settings=get_current_settings().copy_with_update(
                updates={PREFECT_API_URL: api_url}
            ),
        ):
            invoke_and_assert(
                command=["server", "start", "--port", str(unused_tcp_port)],
                expected_code=0,
            )

        mock_fg = server_runners["foreground"]
        assert mock_fg.called
        server_settings = mock_fg.call_args[0][1]
        expected_local_url = f"http://127.0.0.1:{unused_tcp_port}/api"
        assert "PREFECT_SERVER_UI_API_URL" not in server_settings
        assert server_settings["PREFECT__SERVER_LOCAL_UI_API_URL"] == expected_local_url

        monkeypatch.setenv("PREFECT__SERVER_LOCAL_UI_API_URL", expected_local_url)
        with temporary_settings({PREFECT_API_URL: api_url}):
            ui_app = create_ui_app(ephemeral=True)
            client = TestClient(ui_app, base_url=f"http://127.0.0.1:{unused_tcp_port}")
            response = client.get(
                "/ui-settings",
                headers={"Referer": f"http://127.0.0.1:{unused_tcp_port}/"},
            )
            response.raise_for_status()
            assert response.json()["api_url"] == expected_local_url

    @pytest.mark.parametrize(
        ("filename", "content", "api_url"),
        [
            (
                "prefect.toml",
                '[api]\nurl = "https://prefect.example.com/api"\n',
                "https://prefect.example.com/api",
            ),
            (
                "prefect.toml",
                '[api]\nurl = "https://prefect.example.com/prefect/api"\n',
                "https://prefect.example.com/prefect/api",
            ),
            (
                ".env",
                'PREFECT_API_URL="https://prefect.example.com/api"\n',
                "https://prefect.example.com/api",
            ),
            (
                "pyproject.toml",
                '[tool.prefect.api]\nurl = "https://prefect.example.com/api"\n',
                "https://prefect.example.com/api",
            ),
        ],
    )
    def test_preserves_non_profile_config_file_matching_profile(
        self,
        filename: str,
        content: str,
        api_url: str,
        tmp_path: Path,
        unused_tcp_port: int,
        server_runners: dict[str, MagicMock],
        monkeypatch: pytest.MonkeyPatch,
    ):
        monkeypatch.chdir(tmp_path)
        monkeypatch.delenv("PREFECT_API_URL", raising=False)
        (tmp_path / filename).write_text(content)
        loaded_settings = Settings()
        assert loaded_settings.api.url == api_url
        with SettingsContext(
            profile=Profile(name="proxy", settings={PREFECT_API_URL: api_url}),
            settings=loaded_settings,
        ):
            invoke_and_assert(
                command=["server", "start", "--port", str(unused_tcp_port)],
                expected_code=0,
            )

        mock_fg = server_runners["foreground"]
        assert mock_fg.called
        server_settings = mock_fg.call_args[0][1]
        assert "PREFECT_SERVER_UI_API_URL" not in server_settings
        assert "PREFECT__SERVER_LOCAL_UI_API_URL" not in server_settings

    def test_foreground_single_worker_serves_split_origin_and_loopback(
        self,
        tmp_path: Path,
        unused_tcp_port: int,
        monkeypatch: pytest.MonkeyPatch,
    ):
        monkeypatch.chdir(tmp_path)
        monkeypatch.delenv("PREFECT_API_URL", raising=False)
        monkeypatch.delenv("PREFECT_SERVER_UI_API_URL", raising=False)
        monkeypatch.delenv("PREFECT_UI_API_URL", raising=False)
        monkeypatch.delenv("PREFECT__SERVER_LOCAL_UI_API_URL", raising=False)
        monkeypatch.setattr("prefect.cli._server_utils.prestart_check", MagicMock())
        monkeypatch.setattr("prefect.cli._app.is_interactive", lambda: False)
        monkeypatch.setattr("prefect.logging.configuration.setup_logging", MagicMock())

        api_url = "https://api.example.com/api"
        captured: dict[str, object] = {}

        def fake_uvicorn_run(**kwargs: object) -> None:
            app = kwargs["app"]
            captured["env_value"] = os.environ.get("PREFECT__SERVER_LOCAL_UI_API_URL")
            local_client = TestClient(
                app, base_url=f"http://127.0.0.1:{unused_tcp_port}"
            )
            captured["loopback"] = local_client.get(
                "/ui-settings",
                headers={"Referer": f"http://127.0.0.1:{unused_tcp_port}/"},
            ).json()["api_url"]
            captured["no_referrer"] = local_client.get("/ui-settings").json()["api_url"]
            captured["bare_proxy"] = local_client.get(
                "/ui-settings",
                headers={"Referer": "https://dashboard.example.com/v2/"},
            ).json()["api_url"]
            dashboard_client = TestClient(app, base_url="https://dashboard.example.com")
            captured["split_origin"] = dashboard_client.get(
                "/ui-settings",
                headers={"Referer": f"http://127.0.0.1:{unused_tcp_port}/"},
            ).json()["api_url"]

        monkeypatch.setattr("prefect.cli._server_utils.uvicorn.run", fake_uvicorn_run)

        with SettingsContext(
            profile=Profile(name="split-origin", settings={PREFECT_API_URL: api_url}),
            settings=get_current_settings().copy_with_update(
                updates={
                    PREFECT_API_URL: api_url,
                    PREFECT_UI_STATIC_DIRECTORY: str(tmp_path / "ui-static"),
                }
            ),
        ):
            invoke_and_assert(
                command=["server", "start", "--port", str(unused_tcp_port)],
                expected_code=0,
            )

        expected_local_url = f"http://127.0.0.1:{unused_tcp_port}/api"
        assert captured["env_value"] == expected_local_url
        assert captured["loopback"] == expected_local_url
        assert captured["no_referrer"] == api_url
        assert captured["bare_proxy"] == api_url
        assert captured["split_origin"] == api_url
        assert "PREFECT__SERVER_LOCAL_UI_API_URL" not in os.environ

    def test_foreground_multi_worker_serves_split_origin_and_loopback(
        self,
        tmp_path: Path,
        unused_tcp_port: int,
        monkeypatch: pytest.MonkeyPatch,
    ):
        monkeypatch.chdir(tmp_path)
        api_url = "https://api.example.com/api"
        profiles_path = tmp_path / "profiles.toml"
        with temporary_settings({PREFECT_PROFILES_PATH: profiles_path}):
            save_profiles(
                ProfilesCollection(
                    profiles=[
                        Profile(
                            name="split-origin", settings={PREFECT_API_URL: api_url}
                        )
                    ],
                    active="split-origin",
                )
            )
        monkeypatch.setattr(
            "prefect.cli._server_utils._validate_multi_worker", MagicMock()
        )
        monkeypatch.setattr("prefect.cli._server_utils.prestart_check", MagicMock())
        monkeypatch.setattr("prefect.cli._app.is_interactive", lambda: False)
        monkeypatch.delenv("PREFECT_API_URL", raising=False)
        monkeypatch.delenv("PREFECT_SERVER_UI_API_URL", raising=False)
        monkeypatch.delenv("PREFECT_UI_API_URL", raising=False)
        monkeypatch.delenv("PREFECT__SERVER_LOCAL_UI_API_URL", raising=False)
        monkeypatch.setenv("PREFECT_PROFILES_PATH", str(profiles_path))
        monkeypatch.setenv("PREFECT_PROFILE", "split-origin")
        monkeypatch.setenv("PREFECT_API_DATABASE_MIGRATE_ON_START", "false")
        monkeypatch.setenv("PREFECT_API_BLOCKS_REGISTER_ON_START", "false")

        child_script = (
            "import asyncio, json, os, httpx\n"
            "from prefect.server.api.server import create_app\n"
            "assert os.environ['PREFECT__SERVER_FINAL'] == '1'\n"
            "assert os.environ['PREFECT__SERVER_WEBSERVER_ONLY'] == '1'\n"
            f"port = {unused_tcp_port}\n"
            "async def main():\n"
            "    app = create_app()\n"
            "    async with httpx.AsyncClient("
            "transport=httpx.ASGITransport(app=app), base_url=f'http://127.0.0.1:{port}'"
            ") as client:\n"
            "        local_res = await client.get('/ui-settings', headers={'referer': f'http://127.0.0.1:{port}/'})\n"
            "        local_res.raise_for_status()\n"
            "        no_ref_res = await client.get('/ui-settings')\n"
            "        no_ref_res.raise_for_status()\n"
            "        proxy_res = await client.get('/ui-settings', headers={'host': 'dashboard.example.com', 'referer': f'http://127.0.0.1:{port}/'})\n"
            "        proxy_res.raise_for_status()\n"
            "        print(json.dumps({'local': local_res.json()['api_url'], 'no_ref': no_ref_res.json()['api_url'], 'proxy': proxy_res.json()['api_url']}))\n"
            "asyncio.run(main())\n"
        )
        captured: dict[str, object] = {}

        def fake_uvicorn_run(**kwargs: object) -> None:
            child_env = {
                k: v
                for k, v in os.environ.items()
                if k
                not in {
                    "PREFECT_TEST_MODE",
                    "PREFECT_UNIT_TEST_MODE",
                    "PREFECT_TESTING_TEST_MODE",
                    "PREFECT_TESTING_UNIT_TEST_MODE",
                }
            }
            output = subprocess.check_output(
                [sys.executable, "-c", child_script],
                env=child_env,
                text=True,
            )
            captured["result"] = json.loads(output.strip().splitlines()[-1])

        monkeypatch.setattr("prefect.cli._server_utils.uvicorn.run", fake_uvicorn_run)

        with SettingsContext(
            profile=Profile(name="split-origin", settings={PREFECT_API_URL: api_url}),
            settings=get_current_settings().copy_with_update(
                updates={
                    PREFECT_API_URL: api_url,
                    PREFECT_PROFILES_PATH: profiles_path,
                }
            ),
        ):
            invoke_and_assert(
                command=[
                    "server",
                    "start",
                    "--port",
                    str(unused_tcp_port),
                    "--workers",
                    "2",
                ],
                expected_code=0,
            )

        assert captured["result"] == {
            "local": f"http://127.0.0.1:{unused_tcp_port}/api",
            "no_ref": api_url,
            "proxy": api_url,
        }
        assert "PREFECT__SERVER_LOCAL_UI_API_URL" not in os.environ
        assert "PREFECT__SERVER_FINAL" not in os.environ
        assert "PREFECT__SERVER_WEBSERVER_ONLY" not in os.environ

    @pytest.mark.parametrize("workers", [1, 2])
    def test_foreground_clears_stale_local_ui_api_url_env(
        self,
        workers: int,
        monkeypatch: pytest.MonkeyPatch,
    ):
        stale_url = "http://127.0.0.1:9999/api"
        monkeypatch.setenv("PREFECT__SERVER_LOCAL_UI_API_URL", stale_url)
        seen_in_uvicorn: dict[str, str | None] = {}

        def fake_uvicorn_run(**kwargs: object) -> None:
            seen_in_uvicorn["value"] = os.environ.get(
                "PREFECT__SERVER_LOCAL_UI_API_URL"
            )

        monkeypatch.setattr("prefect.cli._server_utils.uvicorn.run", fake_uvicorn_run)
        monkeypatch.setattr("prefect.server.api.server.create_app", MagicMock())

        _run_in_foreground(
            MagicMock(),
            {"PREFECT_SERVER_LOGGING_LEVEL": "INFO"},
            "127.0.0.1",
            4200,
            5,
            workers > 1,
            workers,
        )

        assert seen_in_uvicorn["value"] is None
        assert os.environ["PREFECT__SERVER_LOCAL_UI_API_URL"] == stale_url

    def test_background_propagates_and_clears_stale_local_ui_api_url_env(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ):
        mock_popen = MagicMock()
        monkeypatch.setattr("prefect.cli._server_utils.subprocess.Popen", mock_popen)
        stale_url = "http://127.0.0.1:9999/api"
        monkeypatch.setenv("PREFECT__SERVER_LOCAL_UI_API_URL", stale_url)

        pid_file = tmp_path / "server.pid"
        _run_in_background(
            MagicMock(),
            pid_file,
            {"PREFECT_SERVER_LOGGING_LEVEL": "INFO"},
            "127.0.0.1",
            4200,
            5,
            False,
            1,
        )
        env_without_override = mock_popen.call_args.kwargs["env"]
        assert "PREFECT__SERVER_LOCAL_UI_API_URL" not in env_without_override
        assert os.environ["PREFECT__SERVER_LOCAL_UI_API_URL"] == stale_url

        expected_local_url = "http://127.0.0.1:4200/api"
        _run_in_background(
            MagicMock(),
            pid_file,
            {
                "PREFECT_SERVER_LOGGING_LEVEL": "INFO",
                "PREFECT__SERVER_LOCAL_UI_API_URL": expected_local_url,
            },
            "127.0.0.1",
            4200,
            5,
            False,
            1,
        )
        env_with_override = mock_popen.call_args.kwargs["env"]
        assert (
            env_with_override["PREFECT__SERVER_LOCAL_UI_API_URL"] == expected_local_url
        )

    def test_foreground_workers_serve_local_ui_api_url_from_ui_settings(
        self,
        unused_tcp_port: int,
        monkeypatch: pytest.MonkeyPatch,
    ):
        cloud_url = "https://api.prefect.cloud/api/accounts/abc/workspaces/def"
        monkeypatch.setattr(
            "prefect.cli._server_utils._validate_multi_worker", MagicMock()
        )
        monkeypatch.setattr("prefect.cli._server_utils.prestart_check", MagicMock())
        monkeypatch.setattr("prefect.cli._app.is_interactive", lambda: False)
        monkeypatch.setenv("PREFECT_API_URL", cloud_url)
        monkeypatch.delenv("PREFECT_SERVER_UI_API_URL", raising=False)
        monkeypatch.delenv("PREFECT_UI_API_URL", raising=False)
        monkeypatch.setenv("PREFECT_API_DATABASE_MIGRATE_ON_START", "false")
        monkeypatch.setenv("PREFECT_API_BLOCKS_REGISTER_ON_START", "false")

        child_script = (
            "import asyncio, json, os, httpx\n"
            "from prefect.server.api.server import create_app\n"
            "assert os.environ['PREFECT__SERVER_FINAL'] == '1'\n"
            "assert os.environ['PREFECT__SERVER_WEBSERVER_ONLY'] == '1'\n"
            "async def main():\n"
            "    app = create_app()\n"
            "    async with httpx.AsyncClient("
            "transport=httpx.ASGITransport(app=app), base_url='http://test'"
            ") as client:\n"
            "        r = await client.get('/ui-settings')\n"
            "        r.raise_for_status()\n"
            "        print(json.dumps(r.json()))\n"
            "asyncio.run(main())\n"
        )
        captured: dict[str, object] = {}

        def fake_uvicorn_run(**kwargs: object) -> None:
            captured["app"] = kwargs["app"]
            captured["factory"] = kwargs["factory"]
            captured["workers"] = kwargs["workers"]
            output = subprocess.check_output(
                [sys.executable, "-c", child_script],
                text=True,
            )
            captured["ui_settings"] = json.loads(output.strip().splitlines()[-1])

        monkeypatch.setattr("prefect.cli._server_utils.uvicorn.run", fake_uvicorn_run)

        with temporary_settings({PREFECT_API_URL: cloud_url}):
            invoke_and_assert(
                command=[
                    "server",
                    "start",
                    "--port",
                    str(unused_tcp_port),
                    "--workers",
                    "2",
                ],
                expected_code=0,
            )

        assert captured["app"] == "prefect.server.api.server:create_app"
        assert captured["factory"] is True
        assert captured["workers"] == 2
        ui_settings = captured["ui_settings"]
        assert isinstance(ui_settings, dict)
        assert ui_settings["api_url"] == f"http://127.0.0.1:{unused_tcp_port}/api"
        assert "PREFECT_SERVER_UI_API_URL" not in os.environ
        assert "PREFECT__SERVER_FINAL" not in os.environ
        assert "PREFECT__SERVER_WEBSERVER_ONLY" not in os.environ

    @pytest.mark.parametrize("workers", [1, 2])
    def test_foreground_restores_env_on_error(
        self,
        workers: int,
        monkeypatch: pytest.MonkeyPatch,
    ):
        monkeypatch.setenv("PREFECT_SERVER_LOGGING_LEVEL", "WARNING")
        monkeypatch.setenv("PREFECT_TEST_UNRELATED_VAR", "keep")
        monkeypatch.delenv("PREFECT_SERVER_UI_API_URL", raising=False)
        monkeypatch.delenv("PREFECT__SERVER_LOCAL_UI_API_URL", raising=False)
        monkeypatch.delenv("PREFECT__SERVER_FINAL", raising=False)
        monkeypatch.delenv("PREFECT__SERVER_WEBSERVER_ONLY", raising=False)
        monkeypatch.setattr(
            "prefect.cli._server_utils.uvicorn.run",
            MagicMock(side_effect=RuntimeError("boom")),
        )
        monkeypatch.setattr("prefect.server.api.server.create_app", MagicMock())

        with pytest.raises(RuntimeError, match="boom"):
            _run_in_foreground(
                MagicMock(),
                {
                    "PREFECT_SERVER_LOGGING_LEVEL": "INFO",
                    "PREFECT_SERVER_UI_API_URL": "http://127.0.0.1:4200/api",
                    "PREFECT__SERVER_LOCAL_UI_API_URL": "http://127.0.0.1:4200/api",
                },
                "127.0.0.1",
                4200,
                5,
                workers > 1,
                workers,
            )

        assert os.environ["PREFECT_SERVER_LOGGING_LEVEL"] == "WARNING"
        assert os.environ["PREFECT_TEST_UNRELATED_VAR"] == "keep"
        assert "PREFECT_SERVER_UI_API_URL" not in os.environ
        assert "PREFECT__SERVER_LOCAL_UI_API_URL" not in os.environ
        assert "PREFECT__SERVER_FINAL" not in os.environ
        assert "PREFECT__SERVER_WEBSERVER_ONLY" not in os.environ

    def test_preserves_non_cloud_env_api_url_for_loopback_reverse_proxy(
        self,
        unused_tcp_port: int,
        server_runners: dict[str, MagicMock],
        monkeypatch: pytest.MonkeyPatch,
    ):
        api_url = "https://prefect.example.com/api"
        monkeypatch.setenv("PREFECT_API_URL", api_url)
        with SettingsContext(
            profile=Profile(name="proxy", settings={PREFECT_API_URL: api_url}),
            settings=get_current_settings().copy_with_update(
                updates={PREFECT_API_URL: api_url}
            ),
        ):
            invoke_and_assert(
                command=["server", "start", "--port", str(unused_tcp_port)],
                expected_code=0,
            )

        mock_fg = server_runners["foreground"]
        assert mock_fg.called
        server_settings = mock_fg.call_args[0][1]
        assert "PREFECT_SERVER_UI_API_URL" not in server_settings
        assert "PREFECT__SERVER_LOCAL_UI_API_URL" not in server_settings

    def test_preserves_non_cloud_non_profile_api_url_for_loopback_reverse_proxy(
        self,
        unused_tcp_port: int,
        server_runners: dict[str, MagicMock],
        monkeypatch: pytest.MonkeyPatch,
    ):
        monkeypatch.delenv("PREFECT_API_URL", raising=False)
        monkeypatch.delenv("PREFECT_API__URL", raising=False)
        api_url = "https://prefect.example.com/api"
        with SettingsContext(
            profile=Profile(name="default", settings={}),
            settings=get_current_settings().copy_with_update(
                updates={PREFECT_API_URL: api_url}
            ),
        ):
            invoke_and_assert(
                command=["server", "start", "--port", str(unused_tcp_port)],
                expected_code=0,
            )

        mock_fg = server_runners["foreground"]
        assert mock_fg.called
        server_settings = mock_fg.call_args[0][1]
        assert "PREFECT_SERVER_UI_API_URL" not in server_settings
        assert "PREFECT__SERVER_LOCAL_UI_API_URL" not in server_settings

    def test_sets_ui_api_url_in_background_mode(
        self,
        tmp_path: Path,
        unused_tcp_port: int,
        server_runners: dict[str, MagicMock],
    ):
        with temporary_settings(
            {
                PREFECT_HOME: tmp_path,
                PREFECT_API_URL: "https://api.prefect.cloud/api/accounts/a/workspaces/b",
            }
        ):
            invoke_and_assert(
                command=[
                    "server",
                    "start",
                    "--port",
                    str(unused_tcp_port),
                    "--background",
                ],
                expected_code=0,
            )

        mock_bg = server_runners["background"]
        assert mock_bg.called
        server_settings = mock_bg.call_args[0][2]
        assert (
            server_settings["PREFECT_SERVER_UI_API_URL"]
            == f"http://127.0.0.1:{unused_tcp_port}/api"
        )

    @pytest.mark.parametrize("setting", [PREFECT_SERVER_UI_API_URL, PREFECT_UI_API_URL])
    def test_preserves_explicit_ui_api_url(
        self,
        setting: object,
        unused_tcp_port: int,
        server_runners: dict[str, MagicMock],
    ):
        with temporary_settings(
            {
                PREFECT_API_URL: "https://api.prefect.cloud/api/accounts/a/workspaces/b",
                setting: "https://proxy.example.com/api",
            }
        ):
            invoke_and_assert(
                command=["server", "start", "--port", str(unused_tcp_port)],
                expected_code=0,
            )

        mock_fg = server_runners["foreground"]
        assert mock_fg.called
        server_settings = mock_fg.call_args[0][1]
        assert "PREFECT_SERVER_UI_API_URL" not in server_settings
        assert "PREFECT__SERVER_LOCAL_UI_API_URL" not in server_settings

    @pytest.mark.parametrize("host", ["0.0.0.0", "::", "0:0:0:0:0:0:0:0"])
    def test_wildcard_host_with_cloud_api_url_uses_relative_api_path(
        self,
        host: str,
        unused_tcp_port: int,
        server_runners: dict[str, MagicMock],
    ):
        with temporary_settings(
            {PREFECT_API_URL: "https://api.prefect.cloud/api/accounts/a/workspaces/b"}
        ):
            invoke_and_assert(
                command=[
                    "server",
                    "start",
                    "--host",
                    host,
                    "--port",
                    str(unused_tcp_port),
                ],
                expected_code=0,
            )

        mock_fg = server_runners["foreground"]
        assert mock_fg.called
        server_settings = mock_fg.call_args[0][1]
        assert server_settings["PREFECT_SERVER_UI_API_URL"] == "/api"

    def test_wildcard_host_with_non_cloud_api_url_preserves_fallback(
        self,
        unused_tcp_port: int,
        server_runners: dict[str, MagicMock],
    ):
        with temporary_settings({PREFECT_API_URL: "https://proxy.example.com/api"}):
            invoke_and_assert(
                command=[
                    "server",
                    "start",
                    "--host",
                    "0.0.0.0",
                    "--port",
                    str(unused_tcp_port),
                ],
                expected_code=0,
            )

        mock_fg = server_runners["foreground"]
        assert mock_fg.called
        server_settings = mock_fg.call_args[0][1]
        assert "PREFECT_SERVER_UI_API_URL" not in server_settings
        assert "PREFECT__SERVER_LOCAL_UI_API_URL" not in server_settings

    @pytest.mark.parametrize("base_path", ["/custom-api", "/custom-api/"])
    def test_respects_custom_api_base_path(
        self,
        base_path: str,
        unused_tcp_port: int,
        server_runners: dict[str, MagicMock],
    ):
        with temporary_settings(
            {
                PREFECT_API_URL: "https://api.prefect.cloud/api/accounts/a/workspaces/b",
                PREFECT_SERVER_API_BASE_PATH: base_path,
            }
        ):
            invoke_and_assert(
                command=["server", "start", "--port", str(unused_tcp_port)],
                expected_code=0,
            )

        mock_fg = server_runners["foreground"]
        assert mock_fg.called
        server_settings = mock_fg.call_args[0][1]
        assert (
            server_settings["PREFECT_SERVER_UI_API_URL"]
            == f"http://127.0.0.1:{unused_tcp_port}/custom-api"
        )
