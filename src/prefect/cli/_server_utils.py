"""Shared server utilities used by both typer and cyclopts CLI implementations."""

from __future__ import annotations

import asyncio
import ipaddress
import os
import shlex
import subprocess
import sys
import textwrap
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Callable
from urllib.parse import SplitResult, urlsplit

import uvicorn
from pydantic_settings import BaseSettings, PydanticBaseSettingsSource

import prefect
import prefect.settings
from prefect.cli._cloud_utils import prompt_select_from_list
from prefect.cli._prompts import prompt
from prefect.context import get_settings_context
from prefect.logging import get_logger
from prefect.settings import (
    PREFECT_API_URL,
    PREFECT_HOME,
    PREFECT_SERVER_API_BASE_PATH,
    Profile,
    get_current_settings,
    load_current_profile,
    load_profiles,
    save_profiles,
    update_current_profile,
)
from prefect.settings.context import temporary_settings
from prefect.settings.models.api import APISettings
from prefect.settings.sources import ProfileSettingsTomlLoader

if TYPE_CHECKING:
    from rich.console import Console

logger = get_logger(__name__)

SERVER_PID_FILE_NAME = "server.pid"
SERVICES_PID_FILE = Path(PREFECT_HOME.value()) / "services.pid"
_LOCAL_UI_API_URL_ENV_VAR = "PREFECT__SERVER_LOCAL_UI_API_URL"


def _format_host_for_url(host: str) -> str:
    """Format a host for use in a URL, adding brackets for IPv6 addresses."""
    try:
        ip = ipaddress.ip_address(host)
        if ip.version == 6:
            return f"[{host}]"
    except ValueError:
        pass  # not an IP address (e.g., hostname)
    return host


def _is_unspecified_host(host: str) -> bool:
    """Return True if host is an unspecified IPv4 or IPv6 wildcard address."""
    try:
        return ipaddress.ip_address(host).is_unspecified
    except ValueError:
        return False


def _is_cloud_api_url(api_url: str, cloud_api_url: str) -> bool:
    """Return True if api_url points to Prefect Cloud."""
    return (
        api_url.startswith(cloud_api_url)
        or urlsplit(api_url).hostname == "api.prefect.cloud"
    )


class _NonProfileAPISettings(APISettings):
    """`APISettings` evaluated against all sources higher-precedence than profiles."""

    @classmethod
    def settings_customise_sources(
        cls,
        settings_cls: type[BaseSettings],
        init_settings: PydanticBaseSettingsSource,
        env_settings: PydanticBaseSettingsSource,
        dotenv_settings: PydanticBaseSettingsSource,
        file_secret_settings: PydanticBaseSettingsSource,
    ) -> tuple[PydanticBaseSettingsSource, ...]:
        sources = super().settings_customise_sources(
            settings_cls,
            init_settings,
            env_settings,
            dotenv_settings,
            file_secret_settings,
        )
        return tuple(
            source
            for source in sources
            if not isinstance(source, ProfileSettingsTomlLoader)
        )


def _normalize_api_path(path: str) -> str:
    """Normalize an API path to a single leading slash and no trailing slash."""
    stripped = path.strip("/")
    return f"/{stripped}" if stripped else "/"


def _is_loopback_host(host: str) -> bool:
    """Return True if host refers to the local loopback interface."""
    if host.isascii() and host.removesuffix(".").lower() == "localhost":
        return True
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return False
    return ip.is_loopback or (
        isinstance(ip, ipaddress.IPv6Address)
        and ip.ipv4_mapped is not None
        and ip.ipv4_mapped.is_loopback
    )


def _targets_local_server(
    parsed_api: SplitResult, host: str, base_url: str, api_path: str
) -> bool:
    """Return True if parsed_api already targets this local server."""
    parsed_base = urlsplit(base_url)
    api_port = parsed_api.port or (443 if parsed_api.scheme == "https" else 80)
    base_port = parsed_base.port or 80
    if (
        parsed_api.scheme != parsed_base.scheme
        or api_port != base_port
        or _normalize_api_path(parsed_api.path) != api_path
    ):
        return False
    api_host = parsed_api.hostname
    if api_host is None:
        return False
    return api_host.lower() == host.lower() or (
        _is_loopback_host(api_host) and _is_loopback_host(host)
    )


def _is_api_url_from_profile(api_url: str) -> bool:
    """Return True if api_url comes solely from the active profile."""
    profile = get_settings_context().profile
    if profile is None or profile.settings.get(PREFECT_API_URL) != api_url:
        return False
    return not _NonProfileAPISettings().url


def _resolve_ui_api_settings(host: str, base_url: str) -> dict[str, str]:
    """Resolve UI API URL overrides for a locally started server unless explicitly set.

    A non-Cloud `api.url` configured in a profile can represent either an
    unrelated remote profile or a reverse-proxied deployment where the UI and
    API live on different hosts (e.g. `https://dashboard.example.com` and
    `https://api.example.com/api`). Rather than overwriting `server.ui.api_url`
    with `/api` — which breaks split-origin proxies — we preserve the
    configured `api.url` and provide this server's local URL via
    `PREFECT__SERVER_LOCAL_UI_API_URL` so `/ui-settings` uses it only for
    direct local loopback requests.

    We preserve the documented `api.url` fallback unconditionally whenever
    `server.ui.api_url` is explicitly set, `api.url` is set outside profiles
    (env, `.env`, `prefect.toml`, `pyproject.toml`, secrets), `api.url` uses a
    proxy path prefix or query parameters, `api.url` already targets this local
    server (keeping absolute URLs for the V2 dev UI), or the server does not
    bind to a loopback host.
    """
    settings = get_current_settings()
    if "api_url" in settings.server.ui.model_fields_set:
        return {}

    api_base_path = _normalize_api_path(settings.server.api.base_path or "/api")
    wildcard = _is_unspecified_host(host)
    local_api_url = f"{base_url}{api_base_path}"

    api_url = settings.api.url
    if not isinstance(api_url, str) or not api_url:
        if wildcard:
            return {}
        return {"PREFECT_SERVER_UI_API_URL": local_api_url}

    if _is_cloud_api_url(api_url, settings.cloud.api_url):
        return {
            "PREFECT_SERVER_UI_API_URL": api_base_path if wildcard else local_api_url
        }

    if wildcard or not _is_loopback_host(host):
        return {}

    parsed_api = urlsplit(api_url)
    if parsed_api.query or _normalize_api_path(parsed_api.path) != api_base_path:
        return {}

    if _targets_local_server(parsed_api, host, base_url, api_base_path):
        return {}

    if not _is_api_url_from_profile(api_url):
        return {}

    return {_LOCAL_UI_API_URL_ENV_VAR: local_api_url}


def generate_welcome_blurb(base_url: str, ui_enabled: bool) -> str:
    if PREFECT_SERVER_API_BASE_PATH:
        suffix = PREFECT_SERVER_API_BASE_PATH.value()
    else:
        suffix = "/api"

    blurb = textwrap.dedent(
        r"""
         ___ ___ ___ ___ ___ ___ _____
        | _ \ _ \ __| __| __/ __|_   _|
        |  _/   / _|| _|| _| (__  | |
        |_| |_|_\___|_| |___\___| |_|

        Configure Prefect to communicate with the server with:

            prefect config set PREFECT_API_URL={api_url}

        View the API reference documentation at {docs_url}
        """
    ).format(api_url=base_url + suffix, docs_url=base_url + "/docs")

    visit_dashboard = textwrap.dedent(
        f"""
        Check out the dashboard at {base_url}
        """
    )

    dashboard_not_built = textwrap.dedent(
        """
        The dashboard is not built. It looks like you're on a development version.
        See `prefect dev` for development commands.
        """
    )

    dashboard_disabled = textwrap.dedent(
        """
        The dashboard is disabled. Set `PREFECT_UI_ENABLED=1` to re-enable it.
        """
    )

    if not os.path.exists(prefect.__ui_static_path__):
        blurb += dashboard_not_built
    elif not ui_enabled:
        blurb += dashboard_disabled
    else:
        blurb += visit_dashboard

    return blurb


def prestart_check(console: "Console", base_url: str) -> None:
    """Check if PREFECT_API_URL is set in the current profile. If not, prompt the user to set it.

    Args:
        console: Rich console for output
        base_url: The base URL the server will be running on
    """
    api_url = f"{base_url}/api"
    current_profile = load_current_profile()
    profiles = load_profiles()
    if current_profile and PREFECT_API_URL not in current_profile.settings:
        profiles_with_matching_url = [
            name
            for name, profile in profiles.items()
            if profile.settings.get(PREFECT_API_URL) == api_url
        ]
        if len(profiles_with_matching_url) == 1:
            profiles.set_active(profiles_with_matching_url[0])
            save_profiles(profiles)
            console.print(
                f"Switched to profile {profiles_with_matching_url[0]!r}",
                style="green",
            )
            return
        elif len(profiles_with_matching_url) > 1:
            console.print(
                "Your current profile doesn't have `PREFECT_API_URL` set to the address"
                " of the server that's running. Some of your other profiles do."
            )
            selected_profile = prompt_select_from_list(
                console,
                "Which profile would you like to switch to?",
                sorted(
                    [profile for profile in profiles_with_matching_url],
                ),
            )
            profiles.set_active(selected_profile)
            save_profiles(profiles)
            console.print(f"Switched to profile {selected_profile!r}", style="green")
            return

        console.print(
            "The `PREFECT_API_URL` setting for your current profile doesn't match the"
            " address of the server that's running. You need to set it to communicate"
            " with the server.",
            style="yellow",
        )

        choice = prompt_select_from_list(
            console,
            "How would you like to proceed?",
            [
                (
                    "create",
                    "Create a new profile with `PREFECT_API_URL` set and switch to it",
                ),
                (
                    "set",
                    f"Set `PREFECT_API_URL` in the current profile: {current_profile.name!r}",
                ),
            ],
        )

        if choice == "create":
            while True:
                profile_name = prompt("Enter a new profile name")
                if profile_name in profiles:
                    console.print(
                        f"Profile {profile_name!r} already exists. Please choose a different name.",
                        style="red",
                    )
                else:
                    break

            profiles.add_profile(
                Profile(
                    name=profile_name, settings={PREFECT_API_URL: f"{base_url}/api"}
                )
            )
            profiles.set_active(profile_name)
            save_profiles(profiles)

            console.print(f"Switched to new profile {profile_name!r}", style="green")
        elif choice == "set":
            api_url = prompt(
                "Enter the `PREFECT_API_URL` value", default="http://127.0.0.1:4200/api"
            )
            update_current_profile({PREFECT_API_URL: api_url})
            console.print(
                f"Set `PREFECT_API_URL` to {api_url!r} in the current profile {current_profile.name!r}",
                style="green",
            )


def _validate_multi_worker(workers: int, exit_fn: Callable[[str], object]) -> None:
    """Validate configuration for multi-worker mode.

    Args:
        workers: Number of worker processes.
        exit_fn: Called with an error message when validation fails (e.g.
            `exit_with_error`).
    """
    from prefect.server.utilities.database import get_dialect

    if workers == 1:
        return

    if workers < 1:
        exit_fn("Number of workers must be >= 1")

    settings = get_current_settings()

    try:
        dialect = get_dialect(
            settings.server.database.connection_url.get_secret_value()
        )
    except Exception as e:
        exit_fn(f"Unable to validate database configuration: {e}")

    if dialect.name != "postgresql":
        exit_fn(
            "Multi-worker mode (--workers > 1) is not supported with SQLite database."
        )

    try:
        messaging_cache = settings.server.events.messaging_cache
        messaging_broker = settings.server.events.messaging_broker
        causal_ordering = settings.server.events.causal_ordering
        lease_storage = settings.server.concurrency.lease_storage
    except Exception as e:
        exit_fn(f"Unable to validate messaging configuration: {e}")

    if (
        messaging_cache == "prefect.server.utilities.messaging.memory"
        or messaging_broker == "prefect.server.utilities.messaging.memory"
        or causal_ordering == "prefect.server.events.ordering.memory"
        or lease_storage == "prefect.server.concurrency.lease_storage.memory"
    ):
        error_message = textwrap.dedent(
            """
            Multi-worker mode (--workers > 1) requires Redis for messaging and lease storage.

            Please configure the following settings to use Redis:

                prefect config set PREFECT_MESSAGING_BROKER="prefect_redis.messaging"
                prefect config set PREFECT_MESSAGING_CACHE="prefect_redis.messaging"
                prefect config set PREFECT_SERVER_EVENTS_CAUSAL_ORDERING="prefect_redis.ordering"
                prefect config set PREFECT_SERVER_CONCURRENCY_LEASE_STORAGE="prefect_redis.lease_storage"

            You'll also need to configure your Redis connection:

                export PREFECT_REDIS_MESSAGING_HOST="your-redis-host"
                export PREFECT_REDIS_MESSAGING_PORT="6379"
                export PREFECT_REDIS_MESSAGING_DB="0"

            For complete setup instructions, see:
            https://www.prefect.io/docs/v3/how-to-guides/self-hosted/server-cli#multi-worker-api-server
            https://www.prefect.io/docs/v3/advanced/self-hosted#redis-setup
            """
        ).strip()
        exit_fn(error_message)


def _run_in_background(
    console: "Console",
    pid_file: Path,
    server_settings: dict[str, str],
    host: str,
    port: int,
    keep_alive_timeout: int,
    no_services: bool,
    workers: int,
    *,
    ws_ping_interval: float = 20.0,
    ws_ping_timeout: float = 20.0,
) -> None:
    command = [
        sys.executable,
        "-m",
        "uvicorn",
        "--app-dir",
        str(prefect.__module_path__.parent),
        "--factory",
        "prefect.server.api.server:create_app",
        "--host",
        str(host),
        "--port",
        str(port),
        "--timeout-keep-alive",
        str(keep_alive_timeout),
        "--workers",
        str(workers),
    ]
    command.extend(["--ws-ping-interval", str(ws_ping_interval)])
    command.extend(["--ws-ping-timeout", str(ws_ping_timeout)])
    logger.debug("Opening server process with command: %s", shlex.join(command))

    env = {**os.environ, **server_settings, "PREFECT__SERVER_FINAL": "1"}
    if _LOCAL_UI_API_URL_ENV_VAR not in server_settings:
        env.pop(_LOCAL_UI_API_URL_ENV_VAR, None)
    if no_services:
        env["PREFECT__SERVER_WEBSERVER_ONLY"] = "1"

    process: subprocess.Popen[bytes] | None = None
    try:
        process = subprocess.Popen(
            command,
            env=env,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        pid_file.write_text(str(process.pid))
    except BaseException:
        # Without a valid PID file, `prefect server stop` cannot find the server,
        # so don't leave a running process or an empty PID file behind
        if process is not None:
            process.terminate()
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()
        pid_file.unlink(missing_ok=True)
        raise

    console.print(
        "The Prefect server is running in the background. Run `prefect"
        " server stop` to stop it."
    )


@contextmanager
def _temporary_environment(overrides: dict[str, str | None]) -> Iterator[None]:
    """Temporarily apply environment variable overrides and restore them on exit.

    Passing `None` for a key temporarily unsets it in `os.environ` and restores
    any previous value on exit.
    """
    previous = {key: os.environ.get(key) for key in overrides}
    try:
        for key, value in overrides.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
        yield
    finally:
        for key, value in previous.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value


def _run_in_foreground(
    console: "Console",
    server_settings: dict[str, str],
    host: str,
    port: int,
    keep_alive_timeout: int,
    no_services: bool,
    workers: int,
    *,
    ws_ping_interval: float = 20.0,
    ws_ping_timeout: float = 20.0,
) -> None:
    from prefect.server.api.server import create_app

    prefect_settings = {
        getattr(prefect.settings, k): v
        for k, v in server_settings.items()
        if not k.startswith("PREFECT__")
    }
    internal_env_overrides: dict[str, str | None] = {
        _LOCAL_UI_API_URL_ENV_VAR: server_settings.get(_LOCAL_UI_API_URL_ENV_VAR),
        **{k: v for k, v in server_settings.items() if k.startswith("PREFECT__")},
    }

    try:
        with temporary_settings(prefect_settings):
            if workers == 1:
                with _temporary_environment(internal_env_overrides):
                    uvicorn.run(
                        app=create_app(final=True, webserver_only=no_services),
                        app_dir=str(prefect.__module_path__.parent),
                        host=host,
                        port=port,
                        timeout_keep_alive=keep_alive_timeout,
                        ws_ping_interval=ws_ping_interval,
                        ws_ping_timeout=ws_ping_timeout,
                        log_level=server_settings.get(
                            "PREFECT_SERVER_LOGGING_LEVEL", "info"
                        ).lower(),
                    )

            else:
                env_overrides: dict[str, str | None] = {
                    **internal_env_overrides,
                    **server_settings,
                    "PREFECT__SERVER_FINAL": "1",
                    "PREFECT__SERVER_WEBSERVER_ONLY": "1",
                }
                with _temporary_environment(env_overrides):
                    uvicorn.run(
                        app="prefect.server.api.server:create_app",
                        factory=True,
                        host=host,
                        port=port,
                        timeout_keep_alive=keep_alive_timeout,
                        ws_ping_interval=ws_ping_interval,
                        ws_ping_timeout=ws_ping_timeout,
                        log_level=server_settings.get(
                            "PREFECT_SERVER_LOGGING_LEVEL", "info"
                        ).lower(),
                        workers=workers,
                    )

    finally:
        console.print("Server stopped!")


def _is_process_running(pid: int) -> bool:
    """Check if a process is running by attempting to send signal 0."""
    try:
        os.kill(pid, 0)
        return True
    except (ProcessLookupError, OSError):
        return False


def _read_pid_file(path: Path) -> int | None:
    """Read and validate a PID from a file."""
    try:
        return int(path.read_text())
    except (ValueError, OSError, FileNotFoundError):
        return None


def _write_pid_file(path: Path, pid: int) -> None:
    """Write a PID to a file, creating parent directories if needed."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(str(pid))


def _cleanup_pid_file(path: Path) -> None:
    """Remove PID file and try to cleanup empty parent directory."""
    path.unlink(missing_ok=True)
    try:
        path.parent.rmdir()
    except OSError:
        pass


async def _run_all_services() -> None:
    """Run Service-based services and docket-based perpetual services."""
    from docket import Docket

    from prefect.server.api.background_workers import (
        background_worker_with_services,
    )
    from prefect.server.services.base import Service
    from prefect.settings.context import get_current_settings

    docket_url = get_current_settings().server.docket.url.get_secret_value()

    # Same shutdown ordering as the API server: background jobs finish
    # and publish their deferred state events before the services
    # consuming those events stop.
    async with (
        Docket(name="prefect", url=docket_url, execution_ttl=timedelta(0)) as docket,
        background_worker_with_services(
            docket, Service.running(), ephemeral=False, webserver_only=False
        ),
    ):
        try:
            await asyncio.get_running_loop().create_future()
        except asyncio.CancelledError:
            logger.info("Received cancellation, stopping services...")
