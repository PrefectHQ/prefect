"""Marks server tests that never touch the database, and fails them if they do."""

from __future__ import annotations

import functools
from collections.abc import Generator
from typing import Any
from urllib.parse import urlsplit

import httpx
import pytest
from sqlalchemy import event
from sqlalchemy.engine import URL, Engine

import prefect.server.api.server

GUARDED_DIRECTORIES = ("tests/server/", "tests/events/server/")

# Autouse fixtures that every test gets, plus the opt-in `clear_db`.
# The walk does not start from them, and the guard ignores their setup.
SESSION_FIXTURES = frozenset(
    {
        "db",
        "database_engine",
        "setup_db",
        "clear_db",
        "test_database_connection_url",
        "generate_test_database_connection_url",
        "safety_check_settings",
        "hosted_api_server",
        "use_hosted_api_server",
    }
)

DATABASE_FIXTURES = frozenset(
    {
        "db",
        "session",
        "database_engine",
        "setup_db",
        "print_query",
        "automations_session",
        "app",
        "client",
        "test_client",
        "sync_client",
        "hosted_api_client",
        "hosted_api_server",
        "use_hosted_api_server",
        "ephemeral_client_with_lifespan",
        "client_with_unprotected_block_api",
        "client_without_exceptions",
        "prefect_client",
        "sync_prefect_client",
        "in_memory_prefect_client",
        "test_database_connection_url",
        "enable_ephemeral_server",
    }
)


def needs_database(item: pytest.Function) -> bool:
    if any(
        item.get_closest_marker(name) for name in ("db", "sqlite_only", "postgres_only")
    ):
        return True
    # item.fixturenames includes db for every test through autouse fixtures.
    info = item._fixtureinfo
    requested = set(info.argnames) | {
        name for mark in item.iter_markers(name="usefixtures") for name in mark.args
    }
    pending = list(requested | (set(info.initialnames) - SESSION_FIXTURES))
    seen: set[str] = set()
    while pending:
        name = pending.pop()
        if name in seen:
            continue
        seen.add(name)
        if name in DATABASE_FIXTURES:
            return True
        for fixturedef in info.name2fixturedefs.get(name, ()):
            pending.extend(fixturedef.argnames)
    return False


@pytest.hookimpl(tryfirst=True)
def pytest_collection_modifyitems(items: list[pytest.Item]) -> None:
    for item in items:
        if (
            isinstance(item, pytest.Function)
            and item.nodeid.startswith(GUARDED_DIRECTORIES)
            and not needs_database(item)
        ):
            item.add_marker(pytest.mark.no_db)


class _GuardState:
    ignore_depth: int = 0
    signals: set[str] | None = None
    hosted_api_port: int | None = None


_state = _GuardState()


def _record(signal: str) -> None:
    if _state.signals is not None and not _state.ignore_depth:
        _state.signals.add(signal)


def _record_sql(*args: Any) -> None:
    _record("ran SQL")


def _record_hosted_api_request(request: httpx.Request) -> None:
    if (
        _state.hosted_api_port is not None
        and request.url.port == _state.hosted_api_port
        and request.url.host in {"localhost", "127.0.0.1", "::1"}
    ):
        _record("sent a request to the hosted API server")


def install() -> None:
    """Wrap the database, app and HTTP entry points. Call once per process."""
    event.listen(Engine, "before_cursor_execute", _record_sql)

    get_dialect = URL.get_dialect

    def recording_get_dialect(self: URL, *args: Any, **kwargs: Any) -> Any:
        _record("resolved a database dialect")
        return get_dialect(self, *args, **kwargs)

    URL.get_dialect = recording_get_dialect

    # Cached apps skip dialect resolution.
    create_app = prefect.server.api.server.create_app

    @functools.wraps(create_app)
    def recording_create_app(*args: Any, **kwargs: Any) -> Any:
        _record("called create_app")
        return create_app(*args, **kwargs)

    prefect.server.api.server.create_app = recording_create_app

    # The hosted API runs SQL in a subprocess, outside the engine listener.
    handle_request = httpx.HTTPTransport.handle_request
    handle_async_request = httpx.AsyncHTTPTransport.handle_async_request

    def recording_handle_request(self: Any, request: httpx.Request) -> httpx.Response:
        _record_hosted_api_request(request)
        return handle_request(self, request)

    async def recording_handle_async_request(
        self: Any, request: httpx.Request
    ) -> httpx.Response:
        _record_hosted_api_request(request)
        return await handle_async_request(self, request)

    httpx.HTTPTransport.handle_request = recording_handle_request
    httpx.AsyncHTTPTransport.handle_async_request = recording_handle_async_request


def _ignore() -> None:
    _state.ignore_depth += 1


def _stop_ignoring() -> None:
    _state.ignore_depth -= 1


@pytest.hookimpl(wrapper=True)
def pytest_fixture_setup(
    fixturedef: pytest.FixtureDef[Any], request: pytest.FixtureRequest
) -> Generator[None, Any, Any]:
    session_fixture = fixturedef.argname in SESSION_FIXTURES
    wide_scope = fixturedef.scope != "function"
    if wide_scope:
        # Finalizers run last in, first out. This one runs after the fixture's teardown.
        fixturedef.addfinalizer(_stop_ignoring)
    if session_fixture:
        _ignore()
    try:
        value = yield
    finally:
        if session_fixture:
            _stop_ignoring()
        if wide_scope:
            # This one runs before the fixture's teardown.
            fixturedef.addfinalizer(_ignore)
    if fixturedef.argname == "hosted_api_server":
        _state.hosted_api_port = urlsplit(value).port
    return value


def _guard_phase(item: pytest.Item, phase: str) -> Generator[None, Any, Any]:
    if item.get_closest_marker("no_db") is None:
        return (yield)

    signals: set[str] = set()
    _state.signals = signals
    try:
        result = yield
    finally:
        _state.signals = None
    if signals:
        pytest.fail(
            f"{item.nodeid} is marked no_db, but it {' and '.join(sorted(signals))}"
            f" during {phase}. Add @pytest.mark.db to the test, its class or its module.",
            pytrace=False,
        )
    return result


@pytest.hookimpl(wrapper=True, tryfirst=True)
def pytest_runtest_setup(item: pytest.Item) -> Generator[None, Any, Any]:
    return (yield from _guard_phase(item, "setup"))


@pytest.hookimpl(wrapper=True, tryfirst=True)
def pytest_runtest_call(item: pytest.Item) -> Generator[None, Any, Any]:
    return (yield from _guard_phase(item, "call"))


@pytest.hookimpl(wrapper=True, tryfirst=True)
def pytest_runtest_teardown(item: pytest.Item) -> Generator[None, Any, Any]:
    return (yield from _guard_phase(item, "teardown"))
