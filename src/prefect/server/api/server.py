"""
Defines the Prefect REST API FastAPI app.
"""

from __future__ import annotations

import asyncio
import atexit
import base64
import contextlib
import gc
import hmac
import importlib.metadata
import ipaddress
import json
import logging
import math
import mimetypes
import os
import random
import shutil
import socket
import sqlite3
import subprocess
import sys
import time
from collections.abc import Iterator, Mapping
from contextlib import asynccontextmanager, nullcontext
from datetime import timedelta
from functools import wraps
from hashlib import sha256
from typing import Any, AsyncGenerator, Awaitable, Callable, Optional
from urllib.parse import urlsplit

import anyio
import asyncpg
import httpx
import sqlalchemy as sa
import sqlalchemy.exc
import sqlalchemy.orm.exc
from docket import Docket
from fastapi import Depends, FastAPI, Request, Response
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.openapi.utils import get_openapi
from fastapi.responses import JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from packaging.version import Version
from typing_extensions import Self

import prefect
import prefect.server.api as api
import prefect.settings
from prefect._internal.compatibility.starlette import status
from prefect._internal.observability import configure_logfire
from prefect.client.constants import SERVER_API_VERSION
from prefect.locking._filelock import FileLock
from prefect.logging import get_logger
from prefect.server.api._ui_static import UIBundle, UIVersion, log_ui_static_copy_error
from prefect.server.api.background_workers import (
    background_worker_with_services,
)
from prefect.server.api.dependencies import EnforceMinimumAPIVersion
from prefect.server.database import (
    aprovide_database_interface,
    provide_database_interface,
)
from prefect.server.exceptions import ObjectNotFoundError
from prefect.server.schemas.responses import HTTPErrorResponse, InvalidRequestResponse
from prefect.server.schemas.ui import UISchedulerLookaheadSettings, UISettings
from prefect.server.services.base import RunInEphemeralServers, RunInWebservers, Service
from prefect.server.utilities.database import get_dialect
from prefect.settings import (
    PREFECT_API_LOG_RETRYABLE_ERRORS,
    PREFECT_SERVER_API_BASE_PATH,
    PREFECT_SERVER_EPHEMERAL_STARTUP_TIMEOUT_SECONDS,
    PREFECT_UI_SERVE_BASE,
    get_current_settings,
)
from prefect.utilities.hashing import hash_objects

logfire: Any | None = configure_logfire()

# FastAPI < 0.137 copies routes when including a router; 0.137+ keeps a
# reference to the original via _IncludedRouter.
_FASTAPI_COPIES_ROUTES_ON_INCLUDE: bool = Version(
    importlib.metadata.version("fastapi")
) < Version("0.137.0")

TITLE = "Prefect Server"
API_TITLE = "Prefect REST API"
UI_TITLE = "Prefect REST API UI"
API_VERSION: str = prefect.__version__
# migrations should run only once per app start; the ephemeral API can potentially
# create multiple apps in a single process
LIFESPAN_RAN_FOR_APP: set[Any] = set()

logger: "logging.Logger" = get_logger("server")

enforce_minimum_version: EnforceMinimumAPIVersion = EnforceMinimumAPIVersion(
    # this should be <= SERVER_API_VERSION; clients that send
    # a version header under this value will be rejected
    minimum_api_version="0.8.0",
    logger=logger,
)


API_ROUTERS = (
    api.flows.router,
    api.flow_runs.router,
    api.task_runs.router,
    api.flow_run_states.router,
    api.task_run_states.router,
    api.observed_states.router,
    api.deployments.router,
    api.saved_searches.router,
    api.logs.router,
    api.concurrency_limits.router,
    api.concurrency_limits_v2.router,
    api.block_types.router,
    api.block_documents.router,
    api.workers.router,
    api.task_workers.router,
    api.work_queues.router,
    api.artifacts.router,
    api.block_schemas.router,
    api.block_capabilities.router,
    api.collections.router,
    api.variables.router,
    api.csrf_token.router,
    api.events.router,
    api.automations.router,
    api.templates.router,
    api.ui.flows.router,
    api.ui.flow_runs.router,
    api.ui.schemas.router,
    api.ui.task_runs.router,
    api.admin.router,
    api.root.router,
)

SQLITE_LOCKED_MSG = "database is locked"
UI_VERSION_COOKIE_NAME = "prefect_ui_version"
UI_VERSION_PATH_SEGMENT = "v2"
UI_STATIC_REFERENCE_FILE_NAME = "UI_SERVE_BASE"


class _SQLiteLockedOperationalErrorFilter(logging.Filter):
    """Filter uvicorn error logs for retryable SQLite lock failures."""

    def filter(self, record: logging.LogRecord) -> bool:
        exc: BaseException | None = record.exc_info[1] if record.exc_info else None

        if not isinstance(exc, sqlalchemy.exc.OperationalError):
            return True

        orig_exc = getattr(exc, "orig", None)
        if not isinstance(orig_exc, sqlite3.OperationalError):
            return True

        if getattr(orig_exc, "sqlite_errorname", None) in {
            "SQLITE_BUSY",
            "SQLITE_BUSY_SNAPSHOT",
        } or SQLITE_LOCKED_MSG in getattr(orig_exc, "args", []):
            return get_current_settings().server.log_retryable_errors

        return True


_SQLITE_LOCKED_LOG_FILTER: _SQLiteLockedOperationalErrorFilter | None = None


def _install_sqlite_locked_log_filter() -> None:
    global _SQLITE_LOCKED_LOG_FILTER

    if _SQLITE_LOCKED_LOG_FILTER is not None:
        return

    filter_ = _SQLiteLockedOperationalErrorFilter()
    logging.getLogger("uvicorn.error").addFilter(filter_)
    logging.getLogger("docket.worker").addFilter(filter_)
    _SQLITE_LOCKED_LOG_FILTER = filter_


def _normalize_ui_base_url(base_url: str) -> str:
    if not base_url:
        return "/"

    if not base_url.startswith("/"):
        base_url = f"/{base_url}"

    if base_url != "/":
        base_url = base_url.rstrip("/")

    return base_url or "/"


def _join_ui_path(base_url: str, suffix: str) -> str:
    normalized_base_url = _normalize_ui_base_url(base_url)
    normalized_suffix = f"/{suffix.lstrip('/')}"

    if normalized_base_url == "/":
        return normalized_suffix

    return f"{normalized_base_url}{normalized_suffix}"


def _resolve_ui_base_urls(configured_base_url: str) -> tuple[str, str]:
    normalized_base_url = _normalize_ui_base_url(configured_base_url)
    v2_suffix = f"/{UI_VERSION_PATH_SEGMENT}"

    if normalized_base_url == v2_suffix:
        return "/", normalized_base_url

    if normalized_base_url.endswith(v2_suffix):
        v1_base_url = normalized_base_url[: -len(v2_suffix)] or "/"
        return v1_base_url, normalized_base_url

    return normalized_base_url, _join_ui_path(
        normalized_base_url, UI_VERSION_PATH_SEGMENT
    )


def _path_targets_ui(path: str, base_url: str) -> bool:
    if base_url == "/":
        return path.startswith("/")

    return path == base_url or path.startswith(f"{base_url}/")


def _relative_ui_path(path: str, base_url: str) -> str:
    if base_url == "/":
        return path or "/"

    relative_path = path.removeprefix(base_url)
    return relative_path or "/"


def _build_ui_path(base_url: str, relative_path: str) -> str:
    normalized_base_url = _normalize_ui_base_url(base_url)
    normalized_relative_path = (
        relative_path if relative_path.startswith("/") else f"/{relative_path}"
    )

    if normalized_base_url == "/":
        return normalized_relative_path

    if normalized_relative_path == "/":
        # Preserve the trailing slash so the redirect target falls inside
        # the bundle's mount. Starlette's `Mount` only routes requests
        # whose path starts with `{mount}/`; a bare `{mount}` falls through
        # to whatever else matches, which in practice is the V1 SPA mount
        # at "/" — that returns V1's index.html under the `/v2` URL and
        # the V1 router can't resolve the route.
        return f"{normalized_base_url}/"

    return f"{normalized_base_url}{normalized_relative_path}"


def _looks_like_ui_static_bundle(static_dir: str) -> bool:
    return os.path.exists(os.path.join(static_dir, UI_STATIC_REFERENCE_FILE_NAME))


def _is_html_navigation(request: Request) -> bool:
    if request.method not in {"GET", "HEAD"}:
        return False

    sec_fetch_mode = request.headers.get("sec-fetch-mode")
    sec_fetch_dest = request.headers.get("sec-fetch-dest")
    if sec_fetch_mode == "navigate" or sec_fetch_dest in {"document", "iframe"}:
        return True

    accept = request.headers.get("accept", "").lower()
    return "text/html" in accept


_LOCAL_UI_API_URL_ENV_VAR = "PREFECT__SERVER_LOCAL_UI_API_URL"
_PROXY_FORWARDING_HEADERS = (
    "forwarded",
    "x-forwarded-for",
    "x-forwarded-host",
    "x-forwarded-port",
    "x-forwarded-proto",
    "x-forwarded-scheme",
    "x-real-ip",
)


def _is_loopback_ip(ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    return ip.is_loopback or (
        isinstance(ip, ipaddress.IPv6Address)
        and ip.ipv4_mapped is not None
        and ip.ipv4_mapped.is_loopback
    )


def _is_loopback_host(host: str) -> bool:
    if host.isascii() and host.removesuffix(".").lower() == "localhost":
        return True
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return False
    return _is_loopback_ip(ip)


def _parse_host_port(value: str) -> tuple[str, int | None] | None:
    """Strictly parse a host[:port] value and return `(host, port)`, or None."""
    stripped = value.strip()
    if not stripped or any(ch.isspace() or ch in "/?#@\\" for ch in stripped):
        return None

    port_str: str | None = None
    if stripped.startswith("["):
        end_bracket = stripped.find("]")
        if end_bracket == -1:
            return None
        host = stripped[1:end_bracket]
        remainder = stripped[end_bracket + 1 :]
        if remainder:
            if not remainder.startswith(":"):
                return None
            port_str = remainder[1:]
        try:
            ip = ipaddress.ip_address(host)
        except ValueError:
            return None
        if ip.version != 6:
            return None
    else:
        if "]" in stripped or stripped.count(":") > 1:
            return None
        if ":" in stripped:
            host, port_str = stripped.split(":", 1)
            if not host:
                return None
        else:
            host = stripped

    if port_str is None:
        return host, None
    if not port_str or not port_str.isascii() or not port_str.isdigit():
        return None
    port = int(port_str)
    if not 1 <= port <= 65535:
        return None
    return host, port


def _parse_loopback_http_url(
    value: str, *, allow_path_or_query: bool
) -> tuple[str, int] | None:
    stripped = value.strip()
    if not stripped:
        return None
    if not allow_path_or_query and any(ch.isspace() for ch in stripped):
        return None
    try:
        parsed = urlsplit(stripped)
    except ValueError:
        return None
    if parsed.scheme.lower() != "http":
        return None
    if not allow_path_or_query and (
        parsed.path
        or parsed.query
        or parsed.fragment
        or "?" in stripped
        or "#" in stripped
    ):
        return None
    parsed_host = _parse_host_port(parsed.netloc)
    if parsed_host is None or not _is_loopback_host(parsed_host[0]):
        return None
    return parsed_host[0], parsed_host[1] or 80


def _is_local_ui_request(request: Request, local_ui_api_url: str) -> bool:
    """Return True only for direct local HTTP loopback UI requests with local origin evidence."""
    try:
        parsed_local = urlsplit(local_ui_api_url)
        expected_port = parsed_local.port or 80
    except ValueError:
        return False
    if parsed_local.scheme.lower() != "http" or parsed_local.hostname is None:
        return False

    if str(request.scope.get("scheme", "")).lower() != "http":
        return False

    if any(header in request.headers for header in _PROXY_FORWARDING_HEADERS):
        return False

    if request.client is not None and request.client.host:
        try:
            client_ip = ipaddress.ip_address(request.client.host)
        except ValueError:
            pass
        else:
            if not _is_loopback_ip(client_ip):
                return False

    host_headers = request.headers.getlist("host")
    if len(host_headers) != 1:
        return False
    parsed_host = _parse_host_port(host_headers[0])
    if parsed_host is None:
        return False
    host, port = parsed_host
    if not _is_loopback_host(host) or (port or 80) != expected_port:
        return False

    origin_headers = request.headers.getlist("origin")
    referer_headers = request.headers.getlist("referer")
    if not origin_headers and not referer_headers:
        return False

    for origin in origin_headers:
        if _parse_loopback_http_url(origin, allow_path_or_query=False) is None:
            return False

    for referer in referer_headers:
        parsed_referer = _parse_loopback_http_url(referer, allow_path_or_query=True)
        if parsed_referer is None:
            return False
        if not origin_headers and parsed_referer[1] != expected_port:
            return False

    return True


def _resolve_request_ui_api_url(request: Request) -> str:
    settings = get_current_settings()
    local_ui_api_url = os.environ.get(_LOCAL_UI_API_URL_ENV_VAR)
    if (
        local_ui_api_url
        and "api_url" not in settings.server.ui.model_fields_set
        and _is_local_ui_request(request, local_ui_api_url)
    ):
        return local_ui_api_url
    api_url = settings.server.ui.api_url
    assert api_url is not None
    return api_url


class RequestLimitMiddleware:
    """
    A middleware that limits the number of concurrent requests handled by the API.

    This is a blunt tool for limiting SQLite concurrent writes which will cause failures
    at high volume. Ideally, we would only apply the limit to routes that perform
    writes.
    """

    def __init__(self, app: Any, limit: float):
        self.app = app
        self._limiter = anyio.CapacityLimiter(limit)

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        async with self._limiter:
            await self.app(scope, receive, send)


async def validation_exception_handler(
    request: Request, exc: RequestValidationError
) -> JSONResponse:
    """Provide a detailed message for request validation errors."""
    return JSONResponse(
        status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
        content=_json_safe(
            jsonable_encoder(
                {
                    "exception_message": "Invalid request received.",
                    "exception_detail": exc.errors(),
                    "request_body": exc.body,
                }
            )
        ),
    )


def _json_safe(value: Any) -> Any:
    """
    Replace values that cannot be rendered as strict JSON, such as `NaN` or strings
    containing unpaired surrogates, so that invalid input can be echoed back.
    """
    if isinstance(value, float) and not math.isfinite(value):
        return json.dumps(value)
    if isinstance(value, str):
        return value.encode("utf-8", "backslashreplace").decode("utf-8")
    if isinstance(value, dict):
        return {_json_safe(k): _json_safe(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_json_safe(v) for v in value]
    return value


async def integrity_exception_handler(request: Request, exc: Exception) -> JSONResponse:
    """Capture database integrity errors."""
    logger.error("Encountered exception in request:", exc_info=True)
    return JSONResponse(
        content={
            "detail": (
                "Data integrity conflict. This usually means a "
                "unique or foreign key constraint was violated. "
                "See server logs for details."
            )
        },
        status_code=status.HTTP_409_CONFLICT,
    )


def is_invalid_data_exception(exc: Exception) -> bool:
    """
    Whether the database rejected a value as invalid (SQLSTATE class 22, "data
    exception"), e.g. a NUL character or `NaN` in a PostgreSQL JSON value.
    """
    orig = exc.orig if isinstance(exc, sqlalchemy.exc.DBAPIError) else exc
    sqlstate = getattr(orig, "sqlstate", None)
    return isinstance(sqlstate, str) and sqlstate.startswith("22")


def is_client_retryable_exception(exc: Exception) -> bool:
    if is_invalid_data_exception(exc):
        return False

    if isinstance(exc, sqlalchemy.exc.OperationalError) and isinstance(
        exc.orig, sqlite3.OperationalError
    ):
        if getattr(exc.orig, "sqlite_errorname", None) in {
            "SQLITE_BUSY",
            "SQLITE_BUSY_SNAPSHOT",
        } or SQLITE_LOCKED_MSG in getattr(exc.orig, "args", []):
            return True
        else:
            # Avoid falling through to the generic `DBAPIError` case below
            return False

    if isinstance(
        exc,
        (
            sqlalchemy.exc.DBAPIError,
            sqlalchemy.exc.TimeoutError,
            TimeoutError,
            asyncpg.exceptions.QueryCanceledError,
            asyncpg.exceptions.ConnectionDoesNotExistError,
            asyncpg.exceptions.CannotConnectNowError,
            asyncpg.exceptions.PostgresConnectionError,
            # raised unwrapped by asyncpg when the database host does not
            # resolve or refuses the connection, e.g. during a restart
            socket.gaierror,
            ConnectionRefusedError,
            sqlalchemy.exc.InvalidRequestError,
            sqlalchemy.orm.exc.DetachedInstanceError,
        ),
    ):
        return True

    return False


def replace_placeholder_string_in_files(
    directory: str,
    placeholder: str,
    replacement: str,
    allowed_extensions: list[str] | None = None,
) -> None:
    """
    Recursively loops through all files in the given directory and replaces
    a placeholder string.
    """
    if allowed_extensions is None:
        allowed_extensions = [".txt", ".html", ".css", ".js", ".json", ".txt"]

    for root, _, files in os.walk(directory):
        for file in files:
            if any(file.endswith(ext) for ext in allowed_extensions):
                file_path = os.path.join(root, file)

                with open(file_path, "r", encoding="utf-8") as file:
                    file_data = file.read()

                file_data = file_data.replace(placeholder, replacement)

                with open(file_path, "w", encoding="utf-8") as file:
                    file.write(file_data)


def copy_directory(directory: str, path: str) -> None:
    os.makedirs(path, exist_ok=True)
    for item in os.listdir(directory):
        source = os.path.join(directory, item)
        destination = os.path.join(path, item)

        if os.path.isdir(source):
            if os.path.exists(destination):
                shutil.rmtree(destination)
            shutil.copytree(source, destination, symlinks=True)
            # ensure copied files are writeable
            for root, _, files in os.walk(destination):
                for f in files:
                    os.chmod(os.path.join(root, f), 0o700)
        else:
            shutil.copy2(source, destination)
            # Ensure copied file is writeable
            os.chmod(destination, 0o700)


async def custom_internal_exception_handler(
    request: Request, exc: Exception
) -> JSONResponse:
    """
    Log a detailed exception for internal server errors before returning.

    Send 422 for values the database rejected and 503 for errors clients can retry on.
    """
    if is_invalid_data_exception(exc):
        logger.warning("Database rejected a value in request:", exc_info=True)
        return JSONResponse(
            content={
                "exception_message": "Invalid request received.",
                "exception_detail": [
                    {
                        "type": "value_error",
                        "loc": ["body"],
                        "msg": (
                            "The database rejected a value in the request. This "
                            "usually means a string contains a NUL character or a "
                            "JSON value contains NaN or Infinity. See server logs "
                            "for details."
                        ),
                    }
                ],
            },
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
        )

    if is_client_retryable_exception(exc):
        if PREFECT_API_LOG_RETRYABLE_ERRORS.value():
            logger.error("Encountered retryable exception in request:", exc_info=True)

        return JSONResponse(
            content={"exception_message": "Service Unavailable"},
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
        )

    logger.error("Encountered exception in request:", exc_info=True)

    return JSONResponse(
        content={"exception_message": "Internal Server Error"},
        status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
    )


async def prefect_object_not_found_exception_handler(
    request: Request, exc: ObjectNotFoundError
) -> JSONResponse:
    """Return 404 status code on object not found exceptions."""
    return JSONResponse(
        content={"exception_message": str(exc)}, status_code=status.HTTP_404_NOT_FOUND
    )


API_APP_CACHE: dict[tuple[str, str | None], FastAPI] = {}


# API routes depend on async variants of these dependencies so FastAPI resolves
# them on the event loop. Overrides registered for an original dependency still
# apply to the routes.
_ORIGINAL_DEPENDENCIES: dict[Callable[..., Any], Callable[..., Any]] = {
    aprovide_database_interface: provide_database_interface,
    api.dependencies.aprovide_request_api_version: (
        api.dependencies.provide_request_api_version
    ),
    api.dependencies.aget_created_by: api.dependencies.get_created_by,
    api.dependencies.aget_updated_by: api.dependencies.get_updated_by,
    api.dependencies.ais_ephemeral_request: api.dependencies.is_ephemeral_request,
    api.dependencies.aget_prefect_client_version: (
        api.dependencies.get_prefect_client_version
    ),
    api.dependencies.adocket: api.dependencies.docket,
    api.events.averified_page_token: api.events.verified_page_token,
    api.workers.provide_worker_lookups: api.workers.WorkerLookups,
}


class _DependencyOverrides(Mapping[Callable[..., Any], Callable[..., Any]]):
    """
    An app's dependency overrides, where an override registered for a route's
    dependency takes precedence over one registered for its original dependency.
    """

    def __init__(self, overrides: Mapping[Callable[..., Any], Callable[..., Any]]):
        self._overrides = overrides

    def __getitem__(self, dependency: Callable[..., Any]) -> Callable[..., Any]:
        try:
            return self._overrides[dependency]
        except KeyError:
            if dependency not in _ORIGINAL_DEPENDENCIES:
                raise
            return self._overrides[_ORIGINAL_DEPENDENCIES[dependency]]

    def __iter__(self) -> Iterator[Callable[..., Any]]:
        return iter(self._overrides)

    def __len__(self) -> int:
        return len(self._overrides)


class _DependencyOverridesProvider:
    """Provides an app's dependency overrides to the routes it includes."""

    def __init__(self, app: FastAPI):
        self._app = app

    @property
    def dependency_overrides(
        self,
    ) -> Mapping[Callable[..., Any], Callable[..., Any]]:
        overrides = self._app.dependency_overrides
        if not overrides:
            # FastAPI skips override lookups for an empty mapping.
            return overrides
        return _DependencyOverrides(overrides)


def create_api_app(
    dependencies: list[Any] | None = None,
    health_check_path: str = "/health",
    version_check_path: str = "/version",
    fast_api_app_kwargs: dict[str, Any] | None = None,
    final: bool = False,
    ignore_cache: bool = False,
) -> FastAPI:
    """
    Create a FastAPI app that includes the Prefect REST API

    Args:
        dependencies: a list of global dependencies to add to each Prefect REST API router
        health_check_path: the health check route path
        fast_api_app_kwargs: kwargs to pass to the FastAPI constructor
        final: whether this will be the last instance of the Prefect server to be
            created in this process, so that additional optimizations may be applied
        ignore_cache: if set, a new app will be created even if the settings and fast_api_app_kwargs match
            an existing app in the cache

    Returns:
        a FastAPI app that serves the Prefect REST API
    """
    cache_key = (
        prefect.settings.get_current_settings().hash_key(),
        hash_objects(fast_api_app_kwargs) if fast_api_app_kwargs else None,
    )

    if cache_key in API_APP_CACHE and not ignore_cache:
        return API_APP_CACHE[cache_key]

    fast_api_app_kwargs = fast_api_app_kwargs or {}
    api_app = FastAPI(
        title=API_TITLE,
        **{
            "generate_unique_id_function": lambda route: route.name,
            **fast_api_app_kwargs,
        },
    )
    api_app.router.dependency_overrides_provider = _DependencyOverridesProvider(api_app)

    if logfire:
        logfire.instrument_fastapi(api_app)  # pyright: ignore

    api_app.add_middleware(GZipMiddleware)

    @api_app.get(health_check_path, tags=["Root"])
    async def health_check() -> bool:  # type: ignore[reportUnusedFunction]
        return True

    @api_app.get(version_check_path, tags=["Root"])
    async def server_version() -> str:  # type: ignore[reportUnusedFunction]
        return SERVER_API_VERSION

    # always include version checking
    if dependencies is None:
        dependencies = [Depends(enforce_minimum_version)]
    else:
        dependencies.append(Depends(enforce_minimum_version))

    for router in API_ROUTERS:
        api_app.include_router(router, dependencies=dependencies)
        if final and _FASTAPI_COPIES_ROUTES_ON_INCLUDE:
            # When including a router, older versions of FastAPI (< 0.137) copy
            # the routes and build entirely new Pydantic models.  Since Prefect
            # does not reuse routers, we can delete the originals to reclaim
            # ~50-55 MB of memory.
            #
            # FastAPI 0.137+ wraps included routers in an _IncludedRouter that
            # references the original router for request matching, so the
            # originals must be kept.  The duplication no longer occurs in this
            # case either, so the optimisation is unnecessary.
            del router.routes

    if final:
        gc.collect()

    @api_app.middleware("http")
    async def default_content_type(request: Request, call_next: Any):  # type: ignore[reportUnusedFunction]
        # Older Prefect clients (<3.6.19) sent JSON bodies via httpx's
        # content= parameter, which omits the Content-Type header.
        # FastAPI >=0.132.0 requires Content-Type: application/json to
        # parse request bodies. Default it here for backward compat.
        if (
            request.method in {"POST", "PUT", "PATCH"}
            and "content-type" not in request.headers
            and int(request.headers.get("content-length", "0")) > 0
        ):
            request.scope["headers"] = [
                *request.scope["headers"],
                (b"content-type", b"application/json"),
            ]
        return await call_next(request)

    auth_string = prefect.settings.PREFECT_SERVER_API_AUTH_STRING.value()

    if auth_string is not None:
        health_check_paths = {health_check_path, "/ready"}

        @api_app.middleware("http")
        async def token_validation(request: Request, call_next: Any):  # type: ignore[reportUnusedFunction]
            header_token = request.headers.get("Authorization")

            # Allow unauthenticated health/ready probes (e.g. k8s).
            # Use scope["path"] (not request.url.path) because url.path
            # can be spoofed via Host header manipulation. Use exact path
            # matching (not suffix matching) to prevent auth bypass via
            # crafted paths like /variables/name/system-health.
            scope = request.scope
            app_path = scope["path"].removeprefix(scope.get("root_path", ""))
            if app_path in health_check_paths and request.method.upper() == "GET":
                return await call_next(request)
            try:
                if header_token is None:
                    return JSONResponse(
                        status_code=status.HTTP_401_UNAUTHORIZED,
                        content={"exception_message": "Unauthorized"},
                    )
                scheme, creds = header_token.split()
                assert scheme == "Basic"
                decoded = base64.b64decode(creds).decode("utf-8")
            except Exception:
                return JSONResponse(
                    status_code=status.HTTP_401_UNAUTHORIZED,
                    content={"exception_message": "Unauthorized"},
                )
            if not hmac.compare_digest(decoded, auth_string):
                return JSONResponse(
                    status_code=status.HTTP_401_UNAUTHORIZED,
                    content={"exception_message": "Unauthorized"},
                )
            return await call_next(request)

    API_APP_CACHE[cache_key] = api_app

    return api_app


def create_ui_app(ephemeral: bool) -> FastAPI:
    ui_app = FastAPI(title=UI_TITLE)
    configured_default_ui: UIVersion = (
        "v2" if prefect.settings.get_current_settings().server.ui.v2_enabled else "v1"
    )
    if configured_default_ui == "v1":
        logger.warning(
            "Setting `PREFECT_SERVER_UI_V2_ENABLED=false` is deprecated. The V1 UI"
            " will be removed in Prefect 3.10, and this setting will no longer have"
            " any effect. Unset `PREFECT_SERVER_UI_V2_ENABLED` to use the V2 UI."
        )
    v1_base_url, v2_base_url = _resolve_ui_base_urls(PREFECT_UI_SERVE_BASE.value())
    ui_settings_path = _join_ui_path(v1_base_url, "ui-settings")
    static_directory_root = prefect.settings.PREFECT_UI_STATIC_DIRECTORY.value()
    mounted_bundles: dict[UIVersion, UIBundle] = {}

    if os.name == "nt":
        # Windows defaults to text/plain for .js files
        mimetypes.init()
        mimetypes.add_type("application/javascript", ".js")

    def available_ui_versions() -> list[UIVersion]:
        return [version for version in ("v1", "v2") if version in mounted_bundles]

    def default_ui() -> UIVersion:
        available_uis = available_ui_versions()
        if configured_default_ui in available_uis:
            return configured_default_ui
        if available_uis:
            return available_uis[0]
        return configured_default_ui

    def build_static_dir(version: UIVersion, default_subpath: str) -> str:
        if static_directory_root:
            if version == "v1" and _looks_like_ui_static_bundle(static_directory_root):
                return static_directory_root
            return os.path.join(static_directory_root, version)
        return default_subpath

    bundles = [
        UIBundle(
            version="v1",
            source_static_path=str(prefect.__ui_static_path__),
            static_dir=build_static_dir("v1", str(prefect.__ui_static_subpath__)),
            base_url=v1_base_url,
            cache_key=f"v1:{prefect.__version__}:{v1_base_url}",
        ),
        UIBundle(
            version="v2",
            source_static_path=str(prefect.__ui_v2_static_path__),
            static_dir=build_static_dir("v2", str(prefect.__ui_v2_static_subpath__)),
            base_url=v2_base_url,
            cache_key=f"v2:{prefect.__version__}:{v2_base_url}",
        ),
    ]

    @ui_app.get(ui_settings_path)
    def ui_settings(request: Request) -> UISettings:  # type: ignore[reportUnusedFunction]
        scheduler_settings = get_current_settings().server.services.scheduler
        return UISettings(
            api_url=_resolve_request_ui_api_url(request),
            csrf_enabled=prefect.settings.PREFECT_SERVER_CSRF_PROTECTION_ENABLED.value(),
            auth="BASIC"
            if prefect.settings.PREFECT_SERVER_API_AUTH_STRING.value()
            else None,
            flags=[],
            default_ui=default_ui(),
            available_uis=available_ui_versions(),
            v1_base_url=v1_base_url if "v1" in mounted_bundles else None,
            v2_base_url=v2_base_url if "v2" in mounted_bundles else None,
            scheduler_lookahead=UISchedulerLookaheadSettings(
                min_runs=scheduler_settings.min_runs,
                min_scheduled_time_seconds=(
                    scheduler_settings.min_scheduled_time.total_seconds()
                ),
                max_runs=scheduler_settings.max_runs,
                max_scheduled_time_seconds=(
                    scheduler_settings.max_scheduled_time.total_seconds()
                ),
            ),
        )

    @ui_app.middleware("http")
    async def redirect_to_preferred_ui(request: Request, call_next: Any):  # type: ignore[reportUnusedFunction]
        scope_path = request.scope["path"]
        path = scope_path.removeprefix(request.scope.get("root_path", "")) or "/"

        if (
            not _is_html_navigation(request)
            or not available_ui_versions()
            or path.endswith("/ui-settings")
        ):
            return await call_next(request)

        requested_ui: UIVersion | None = None
        relative_path: str | None = None
        if _path_targets_ui(path, v2_base_url):
            requested_ui = "v2"
            relative_path = _relative_ui_path(path, v2_base_url)
        elif _path_targets_ui(path, v1_base_url):
            requested_ui = "v1"
            relative_path = _relative_ui_path(path, v1_base_url)

        if requested_ui is None or relative_path is None:
            return await call_next(request)

        if requested_ui == "v2":
            if requested_ui in mounted_bundles:
                return await call_next(request)
        elif relative_path != "/":
            return await call_next(request)

        requested_cookie_ui = request.cookies.get(UI_VERSION_COOKIE_NAME)
        preferred_ui = (
            requested_cookie_ui
            if requested_cookie_ui in available_ui_versions()
            else default_ui()
        )

        if preferred_ui == requested_ui:
            return await call_next(request)

        redirect_path = _build_ui_path(
            mounted_bundles[preferred_ui].base_url,
            relative_path,
        )
        scope_prefix = (
            scope_path[: -len(path)]
            if scope_path.endswith(path) and path != "/"
            else request.scope.get("root_path", "")
        )
        redirect_url = f"{scope_prefix}{redirect_path}"
        if request.url.query:
            redirect_url = f"{redirect_url}?{request.url.query}"
        return RedirectResponse(
            url=redirect_url,
            status_code=status.HTTP_307_TEMPORARY_REDIRECT,
        )

    def reference_file_matches_cache_key(bundle: UIBundle) -> bool:
        reference_file_path = os.path.join(
            bundle.static_dir, UI_STATIC_REFERENCE_FILE_NAME
        )

        if os.path.exists(bundle.static_dir):
            try:
                with open(reference_file_path, "r") as f:
                    return f.read() == bundle.cache_key
            except FileNotFoundError:
                return False
        else:
            return False

    def create_ui_static_subpath(bundle: UIBundle) -> None:
        if os.path.isdir(bundle.static_dir):
            shutil.rmtree(bundle.static_dir)

        os.makedirs(bundle.static_dir)
        copy_directory(bundle.source_static_path, bundle.static_dir)
        replace_placeholder_string_in_files(
            bundle.static_dir,
            "/PREFECT_UI_SERVE_BASE_REPLACE_PLACEHOLDER",
            "" if bundle.base_url == "/" else bundle.base_url,
        )

        # Create a file to indicate that the static files have been copied
        # This is used to determine if the static files need to be copied again
        # when the server is restarted
        with open(
            os.path.join(bundle.static_dir, UI_STATIC_REFERENCE_FILE_NAME), "w"
        ) as f:
            f.write(bundle.cache_key)

    ui_app.add_middleware(GZipMiddleware)

    if prefect.settings.PREFECT_UI_ENABLED.value() and not ephemeral:
        for bundle in bundles:
            if not os.path.exists(bundle.source_static_path):
                continue

            if not reference_file_matches_cache_key(bundle):
                lock_path = os.path.join(
                    os.path.dirname(bundle.static_dir),
                    f".{bundle.version}_ui_static.lock",
                )
                lock = FileLock(lock_path, timeout=90)
                try:
                    lock.acquire()
                    try:
                        # Re-check after acquiring the lock; another worker
                        # may have completed the copy while we waited.
                        if not reference_file_matches_cache_key(bundle):
                            create_ui_static_subpath(bundle)
                    finally:
                        lock.release()
                except OSError as exc:
                    log_ui_static_copy_error(bundle, exc, logger)
                    continue

            mounted_bundles[bundle.version] = bundle

        for version in ("v2", "v1"):
            bundle = mounted_bundles.get(version)
            if bundle is None:
                continue

            ui_app.frontend(
                bundle.base_url,
                directory=bundle.static_dir,
                fallback="index.html",
            )

    return ui_app


APP_CACHE: dict[tuple[prefect.settings.Settings, bool], FastAPI] = {}


def _memoize_block_auto_registration(
    fn: Callable[[], Awaitable[None]],
) -> Callable[[], Awaitable[None]]:
    """
    Decorator to handle skipping the wrapped function if the block registry has
    not changed since the last invocation
    """
    import prefect.plugins
    from prefect.blocks.core import Block
    from prefect.server.models.block_registration import (
        _load_collection_blocks_data,
        read_block_auto_registration_hash,
        write_block_auto_registration_hash,
    )
    from prefect.utilities.dispatch import get_registry_for_type

    @wraps(fn)
    async def wrapper(*args: Any, **kwargs: Any) -> None:
        settings = get_current_settings()
        if not settings.server.memoize_block_auto_registration:
            await fn(*args, **kwargs)
            return

        # Ensure collections are imported and have the opportunity to register types
        # before loading the registry
        prefect.plugins.load_prefect_collections()

        blocks_registry = get_registry_for_type(Block)
        collection_blocks_data = await _load_collection_blocks_data()
        current_blocks_loading_hash = hash_objects(
            blocks_registry,
            collection_blocks_data,
            hash_algo=sha256,
        )

        if current_blocks_loading_hash is not None:
            try:
                db = provide_database_interface()
                async with db.session_context() as session:
                    saved_blocks_loading_hash = await read_block_auto_registration_hash(
                        session
                    )

                if saved_blocks_loading_hash == current_blocks_loading_hash:
                    if settings.debug_mode:
                        logger.debug(
                            "Skipping block loading due to matching hash for block "
                            "auto-registration found in the server database."
                        )
                    return
            except Exception as exc:
                logger.warning(
                    "Unable to read the block auto-registration memo from the server "
                    f"database: {exc!r}.\nAll blocks will be registered."
                )

        await fn(*args, **kwargs)

        if current_blocks_loading_hash is not None:
            try:
                db = provide_database_interface()
                async with db.session_context(begin_transaction=True) as session:
                    await write_block_auto_registration_hash(
                        session, current_blocks_loading_hash
                    )
            except Exception as exc:
                logger.warning(
                    "Unable to write the block auto-registration memo to the server "
                    f"database after block auto-registration: {exc!r}.\n"
                    "Subsequent server startups may perform block auto-registration, "
                    "which may result in slower server startup."
                )

    return wrapper


def _log_worker_channel_config() -> None:
    """Log worker channel queue backend and key configuration at startup."""
    wc_settings = prefect.settings.get_current_settings().server.worker_channel
    logger.debug(
        "Worker channel configuration: "
        "cleanup_queue_storage=%s "
        "cleanup_lease_seconds=%s "
        "cleanup_max_delivery_attempts=%s "
        "cleanup_completed_idempotency_retention_seconds=%s",
        wc_settings.cleanup_queue_storage,
        wc_settings.cleanup_lease_seconds,
        wc_settings.cleanup_max_delivery_attempts,
        wc_settings.cleanup_completed_idempotency_retention_seconds,
    )


def create_app(
    settings: Optional[prefect.settings.Settings] = None,
    ephemeral: bool = False,
    webserver_only: bool = False,
    final: bool = False,
    ignore_cache: bool = False,
) -> FastAPI:
    """
    Create a FastAPI app that includes the Prefect REST API and UI

    Args:
        settings: The settings to use to create the app. If not set, settings are pulled
            from the context.
        ephemeral: If set, the application will be treated as ephemeral. The UI
            and services will be disabled.
        webserver_only: If set, the webserver and UI will be available but all background
            services will be disabled.
        final: whether this will be the last instance of the Prefect server to be
            created in this process, so that additional optimizations may be applied
        ignore_cache: If set, a new application will be created even if the settings
            match. Otherwise, an application is returned from the cache.
    """
    settings = settings or prefect.settings.get_current_settings()
    cache_key = (settings.hash_key(), ephemeral, webserver_only)
    ephemeral = ephemeral or bool(os.getenv("PREFECT__SERVER_EPHEMERAL"))
    webserver_only = webserver_only or bool(os.getenv("PREFECT__SERVER_WEBSERVER_ONLY"))
    final = final or bool(os.getenv("PREFECT__SERVER_FINAL"))

    from prefect.logging.configuration import setup_logging

    setup_logging()

    if cache_key in APP_CACHE and not ignore_cache:
        return APP_CACHE[cache_key]

    # TODO: Move these startup functions out of this closure into the top-level or
    #       another dedicated location
    async def run_migrations():
        """Ensure the database is created and up to date with the current migrations"""
        if prefect.settings.PREFECT_API_DATABASE_MIGRATE_ON_START:
            from prefect.server.database import provide_database_interface

            db = provide_database_interface()
            await db.create_db()

    @_memoize_block_auto_registration
    async def add_block_types():
        """Add all registered blocks to the database"""
        if not prefect.settings.PREFECT_API_BLOCKS_REGISTER_ON_START:
            return

        from prefect.server.database import provide_database_interface
        from prefect.server.models.block_registration import run_block_auto_registration

        db = provide_database_interface()
        session = await db.session()

        async with session:
            await run_block_auto_registration(session=session)

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncGenerator[None, None]:
        if app in LIFESPAN_RAN_FOR_APP:
            try:
                yield
            finally:
                # Cached app reuse skips the services/worker teardown
                # below, so drain deferred publishers here too; otherwise
                # a delayed publisher is cancelled when the loop closes.
                from prefect.server.orchestration.instrumentation_policies import (
                    drain_pending_flow_run_state_events,
                )

                await drain_pending_flow_run_state_events()
            return

        await run_migrations()
        await add_block_types()

        _log_worker_channel_config()

        Services: type[Service] | None = (
            RunInWebservers
            if webserver_only
            else RunInEphemeralServers
            if ephemeral
            else Service
        )

        async with Docket(
            name=settings.server.docket.name,
            url=settings.server.docket.url.get_secret_value(),
            execution_ttl=timedelta(0),
        ) as docket:
            api_app.state.docket = docket
            # On shutdown the background worker finishes its in-flight jobs
            # and publishes their deferred state events before the services
            # consuming those events stop.
            async with background_worker_with_services(
                docket,
                Services.running() if Services else nullcontext(),
                ephemeral=ephemeral,
                webserver_only=webserver_only,
            ):
                LIFESPAN_RAN_FOR_APP.add(app)
                yield

    def on_service_exit(service: Service, task: asyncio.Task[None]) -> None:
        """
        Added as a callback for completion of services to log exit
        """
        try:
            # Retrieving the result will raise the exception
            task.result()
        except Exception:
            logger.error(f"{service.name} service failed!", exc_info=True)
        else:
            logger.info(f"{service.name} service stopped!")

    app = FastAPI(
        title=TITLE,
        version=API_VERSION,
        lifespan=lifespan,
    )
    api_app = create_api_app(
        fast_api_app_kwargs={
            "responses": {
                422: {
                    "model": InvalidRequestResponse | HTTPErrorResponse,
                    "description": "Validation Error",
                }
            },
            "exception_handlers": {
                # NOTE: FastAPI special cases the generic `Exception` handler and
                #       registers it as a separate middleware from the others
                Exception: custom_internal_exception_handler,
                RequestValidationError: validation_exception_handler,
                sa.exc.IntegrityError: integrity_exception_handler,
                ObjectNotFoundError: prefect_object_not_found_exception_handler,
            },
        },
        final=final,
        ignore_cache=ignore_cache,
    )
    ui_app = create_ui_app(ephemeral)

    # middleware
    app.add_middleware(
        CORSMiddleware,
        allow_origins=prefect.settings.PREFECT_SERVER_CORS_ALLOWED_ORIGINS.value().split(
            ","
        ),
        allow_methods=prefect.settings.PREFECT_SERVER_CORS_ALLOWED_METHODS.value().split(
            ","
        ),
        allow_headers=prefect.settings.PREFECT_SERVER_CORS_ALLOWED_HEADERS.value().split(
            ","
        ),
    )

    # Limit the number of concurrent requests when using a SQLite database to reduce
    # chance of errors where the database cannot be opened due to a high number of
    # concurrent writes
    if (
        get_dialect(prefect.settings.PREFECT_API_DATABASE_CONNECTION_URL.value()).name
        == "sqlite"
    ):
        _install_sqlite_locked_log_filter()
        app.add_middleware(RequestLimitMiddleware, limit=100)

    if prefect.settings.PREFECT_SERVER_CSRF_PROTECTION_ENABLED.value():
        app.add_middleware(api.middleware.CsrfMiddleware)

    if prefect.settings.PREFECT_API_ENABLE_METRICS:
        from prometheus_client import CONTENT_TYPE_LATEST, generate_latest

        @api_app.get("/metrics")
        async def metrics() -> Response:  # type: ignore[reportUnusedFunction]
            return Response(content=generate_latest(), media_type=CONTENT_TYPE_LATEST)

    api_app.mount(
        "/static",
        StaticFiles(
            directory=os.path.join(
                os.path.dirname(os.path.realpath(__file__)), "static"
            )
        ),
        name="static",
    )
    app.api_app = api_app
    if PREFECT_SERVER_API_BASE_PATH:
        app.mount(PREFECT_SERVER_API_BASE_PATH.value(), app=api_app, name="api")
    else:
        app.mount("/api", app=api_app, name="api")
    app.mount("/", app=ui_app, name="ui")

    def openapi():
        """
        Convenience method for extracting the user facing OpenAPI schema from the API app.

        This method is attached to the global public app for easy access.
        """
        partial_schema = get_openapi(
            title=API_TITLE,
            version=API_VERSION,
            routes=api_app.routes,
        )
        new_schema = partial_schema.copy()

        new_schema["info"]["x-logo"] = {"url": "static/prefect-logo-mark-gradient.png"}
        return new_schema

    app.openapi = openapi

    APP_CACHE[cache_key] = app
    return app


subprocess_server_logger: "logging.Logger" = get_logger()


class SubprocessASGIServer:
    _instances: dict[int | None, "SubprocessASGIServer"] = {}
    _port_range: range = range(8000, 9000)

    def __new__(cls, port: int | None = None, *args: Any, **kwargs: Any) -> Self:
        """
        Return an instance of the server associated with the provided port.
        Prevents multiple instances from being created for the same port.
        """
        if port not in cls._instances:
            instance = super().__new__(cls)
            cls._instances[port] = instance
        return cls._instances[port]

    def __init__(self, port: Optional[int] = None):
        # This ensures initialization happens only once
        if not hasattr(self, "_initialized"):
            self._instance_key: Optional[int] = port
            self.port: Optional[int] = port
            self.server_process: subprocess.Popen[Any] | None = None
            self.running: bool = False
            self._initialized = True

    def find_available_port(self) -> int:
        max_attempts = 10
        for _ in range(max_attempts):
            port = random.choice(self._port_range)
            if self.is_port_available(port):
                return port
            time.sleep(random.uniform(0.1, 0.5))  # Random backoff
        raise RuntimeError("Unable to find an available port after multiple attempts")

    @staticmethod
    def is_port_available(port: int) -> bool:
        with contextlib.closing(
            socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        ) as sock:
            try:
                sock.bind(("127.0.0.1", port))
                return True
            except socket.error:
                return False

    @property
    def address(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    @property
    def api_url(self) -> str:
        return f"{self.address}/api"

    def start(self, timeout: Optional[int] = None) -> None:
        """
        Start the server in a separate process. Safe to call multiple times; only starts
        the server once.

        Args:
            timeout: The maximum time to wait for the server to start
        """
        if not self.running:
            if self.port is None:
                self.port = self.find_available_port()
            assert self.port is not None, "Port must be provided or available"
            help_message = (
                f"Starting temporary server on {self.address}\nSee "
                "https://www.prefect.io/docs/v3/concepts/server#how-to-guides "
                "for more information on running a dedicated Prefect server."
            )
            subprocess_server_logger.info(help_message)
            try:
                self.running = True
                self.server_process = self._run_uvicorn_command()
                atexit.register(self.stop)
                with httpx.Client() as client:
                    response = None
                    elapsed_time = 0
                    max_wait_time = (
                        timeout
                        or PREFECT_SERVER_EPHEMERAL_STARTUP_TIMEOUT_SECONDS.value()
                    )
                    while elapsed_time < max_wait_time:
                        if self.server_process.poll() == 3:
                            self.port = self.find_available_port()
                            self.server_process = self._run_uvicorn_command()
                            continue
                        try:
                            response = client.get(f"{self.api_url}/health")
                        # uvicorn only binds the port after application startup,
                        # so until then another process that reused the port can
                        # accept and drop the connection. Keep polling; if the port
                        # is taken, uvicorn exits with code 3 and we pick a new one.
                        except (
                            httpx.ConnectError,
                            httpx.RemoteProtocolError,
                            httpx.ReadError,
                        ):
                            pass
                        else:
                            if response.status_code == 200:
                                break
                        time.sleep(0.1)
                        elapsed_time += 0.1
                    if response:
                        response.raise_for_status()
                    if not response:
                        error_message = "Timed out while attempting to connect to ephemeral Prefect API server."
                        if self.server_process.poll() is not None:
                            error_message += f" Ephemeral server process exited with code {self.server_process.returncode}."
                        if self.server_process.stdout:
                            error_message += (
                                f" stdout: {self.server_process.stdout.read()}"
                            )
                        if self.server_process.stderr:
                            error_message += (
                                f" stderr: {self.server_process.stderr.read()}"
                            )
                        raise RuntimeError(error_message)
            except Exception:
                self.running = False
                raise

    def _run_uvicorn_command(self) -> subprocess.Popen[Any]:
        # used to turn off serving the UI
        server_env = {
            "PREFECT_UI_ENABLED": "0",
            "PREFECT__SERVER_EPHEMERAL": "1",
            "PREFECT__SERVER_FINAL": "1",
        }
        return subprocess.Popen(
            args=[
                sys.executable,
                "-m",
                "uvicorn",
                "--app-dir",
                str(prefect.__module_path__.parent),
                "--factory",
                "prefect.server.api.server:create_app",
                "--host",
                "127.0.0.1",
                "--port",
                str(self.port),
                "--log-level",
                "error",
                "--lifespan",
                "on",
            ],
            env={
                **os.environ,
                **server_env,
                **get_current_settings().to_environment_variables(exclude_unset=True),
            },
        )

    def stop(self) -> None:
        if self.server_process:
            subprocess_server_logger.info(
                f"Stopping temporary server on {self.address}"
            )
            self.server_process.terminate()
            try:
                self.server_process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                self.server_process.kill()
                # Ensure the process is reaped to avoid ResourceWarning
                self.server_process.wait()
            finally:
                self.server_process = None
        # Use _instance_key (the original port passed to __new__) for cleanup,
        # since self.port may have changed during start() when an available port
        # was assigned.
        instance_key = getattr(self, "_instance_key", self.port)
        if instance_key in self._instances:
            del self._instances[instance_key]
        if self.running:
            self.running = False

    def __enter__(self) -> Self:
        self.start()
        return self

    def __exit__(self, *args: Any) -> None:
        self.stop()
