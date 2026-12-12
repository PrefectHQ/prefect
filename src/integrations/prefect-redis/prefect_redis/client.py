import asyncio
import concurrent.futures
import contextlib
import functools
import os
import threading
import warnings
from typing import Any, Callable, Optional, Union
from urllib.parse import urlparse, urlunparse

from pydantic import Field, model_validator
from redis.asyncio import Redis
from redis.exceptions import RedisError
from typing_extensions import Self, TypeAlias

from prefect.settings.base import (
    PrefectBaseSettings,
    build_settings_config,  # type: ignore[reportPrivateUsage]
)
from prefect_redis.connection import aclose_redis_client, redis_from_url

_UNSET: Any = object()


class RedisMessagingSettings(PrefectBaseSettings):
    """Settings for connecting to Redis.

    Connection can be configured either via a single `url` field
    (e.g. `redis://user:pass@host:6379/0`) or with the individual
    `host`/`port`/`db`/… fields.  When `url` is set it takes
    precedence and the discrete fields are ignored.

    Environment variable: `PREFECT_REDIS_MESSAGING_URL`
    """

    model_config = build_settings_config(
        (
            "redis",
            "messaging",
        ),
        frozen=True,
    )

    url: Optional[str] = Field(
        default=None,
        description=(
            "Full Redis URL (e.g. redis://user:pass@host:6379/0 or "
            "rediss://… for TLS). Also supports redis+sentinel:// and "
            "rediss+sentinel:// for Redis Sentinel; the Sentinel schemes "
            "accept a comma-separated list of members and a master group "
            "name, e.g. "
            "redis+sentinel://sentinel-a:26379,sentinel-b:26379/mymaster. "
            "When set, host/port/db/username/password/ssl are ignored."
        ),
    )
    host: str = Field(default="localhost")
    port: int = Field(default=6379)
    db: int = Field(default=0)
    username: str = Field(default="default")
    password: str = Field(default="")
    health_check_interval: int = Field(
        default=20,
        description="Health check interval for pinging the server; defaults to 20 seconds.",
    )
    ssl: bool = Field(
        default=False,
        description="Whether to use SSL for the Redis connection",
    )
    socket_timeout: Optional[float] = Field(
        default=None,
        description=(
            "Timeout in seconds for socket read operations. "
            "None means no timeout (preserves pre-redis-py-8 behavior)."
        ),
    )
    socket_connect_timeout: Optional[float] = Field(
        default=None,
        description=(
            "Timeout in seconds for socket connect operations. "
            "None means no timeout (preserves pre-redis-py-8 behavior)."
        ),
    )
    protocol: int = Field(
        default=2,
        description=(
            "RESP protocol version. Defaults to 2 for compatibility "
            "with older Redis servers and proxies."
        ),
    )

    _DISCRETE_FIELDS: frozenset[str] = frozenset(
        {"host", "port", "db", "username", "password", "ssl"}
    )

    @model_validator(mode="after")
    def _warn_url_overrides_discrete_fields(self) -> Self:
        conflicting = self._DISCRETE_FIELDS & self.model_fields_set
        if self.url is not None and conflicting:
            warnings.warn(
                f"Redis URL is set; the following fields are ignored: "
                f"{', '.join(sorted(conflicting))}",
            )
        return self


CacheKey: TypeAlias = tuple[
    Callable[..., Any],
    tuple[Any, ...],
    tuple[tuple[str, Any], ...],
    Union[asyncio.AbstractEventLoop, None],
]

_client_cache: dict[CacheKey, Redis] = {}
_client_cache_lock = threading.RLock()


def _reset_client_cache_lock_after_fork() -> None:
    """Reinitialize `_client_cache_lock` in forked child processes."""
    global _client_cache_lock
    _client_cache_lock = threading.RLock()


if hasattr(os, "register_at_fork"):
    try:
        os.register_at_fork(after_in_child=_reset_client_cache_lock_after_fork)
    except RuntimeError:
        pass


def is_cluster_url(url: str) -> bool:
    """Return True if the URL uses the Redis Cluster scheme."""
    return url.partition("://")[0].lower() in {"redis+cluster", "rediss+cluster"}


def normalize_cluster_url(url: str) -> str:
    """Return a redis-py compatible URL for Redis Cluster connections."""
    parsed = urlparse(url)
    if parsed.scheme not in {"redis+cluster", "rediss+cluster"}:
        return url

    return urlunparse(parsed._replace(scheme=parsed.scheme.replace("+cluster", "")))


@functools.cache
def _get_redis_messaging_url() -> str | None:
    return RedisMessagingSettings().url


def cluster_key_prefix(prefix: str, url: str | None = None) -> str:
    """Return a key prefix, hash-tagged when configured for Redis Cluster."""
    url = url or _get_redis_messaging_url()
    if url and is_cluster_url(url):
        return f"{{{prefix}}}"
    return prefix


def redis_key(prefix: str, suffix: str, url: str | None = None) -> str:
    """Return a Redis key rooted at a cluster-aware prefix."""
    return f"{cluster_key_prefix(prefix, url=url)}:{suffix}"


def _raise_cluster_not_supported() -> None:
    raise NotImplementedError(
        "Redis Cluster URLs are detected but not enabled yet. "
        "Cluster support requires hash-slot-safe keys across the Redis-backed "
        "messaging, ordering, lease storage, and cleanup queue subsystems."
    )


def _running_loop() -> Union[asyncio.AbstractEventLoop, None]:
    try:
        return asyncio.get_running_loop()
    except RuntimeError as e:
        if "no running event loop" in str(e):
            return None
        raise


def _extract_raw_socket(transport: Any) -> Any:
    """Return the underlying socket object for a transport, unwrapping TransportSocket."""
    sock = transport.get_extra_info("socket")
    if sock is None:
        return getattr(transport, "_sock", None)
    if callable(getattr(sock, "close", None)):
        return sock
    return getattr(sock, "_sock", None) or getattr(transport, "_sock", None)


def _writer_owning_loop(
    writer: Any, transport: Any = None
) -> Union[asyncio.AbstractEventLoop, None]:
    """Return the event loop owning *writer*, if attached to the writer or its transport."""
    if writer is None:
        return None
    owning_loop = getattr(writer, "_loop", None)
    if owning_loop is None:
        if transport is None:
            transport = getattr(writer, "transport", None)
        owning_loop = getattr(transport, "_loop", None)
    if isinstance(owning_loop, asyncio.AbstractEventLoop):
        return owning_loop
    return None


def _conn_owning_loop(conn: Any) -> Union[asyncio.AbstractEventLoop, None]:
    """Return the event loop owning *conn*, if attached to a writer or transport."""
    return _writer_owning_loop(getattr(conn, "_writer", None))


def _close_connection_pool_sync(
    pool: Any,
    attrs: tuple[str, ...] = ("_available_connections", "_in_use_connections"),
    force_loop: Union[asyncio.AbstractEventLoop, None] = None,
) -> None:
    """Close sockets/transports on a connection pool whose event loop is closed."""
    for attr in attrs:
        connections = getattr(pool, attr, None)
        if not connections:
            continue
        snapshot = (
            list(connections.copy())
            if isinstance(connections, set)
            else list(connections)
        )
        closed_connections = []
        for conn in snapshot:
            reader = getattr(conn, "_reader", None)
            writer = getattr(conn, "_writer", None)
            if attr == "_in_use_connections" and writer is None and reader is None:
                continue
            transport = (
                getattr(writer, "transport", None) if writer is not None else None
            )
            owning_loop = _writer_owning_loop(writer, transport)
            if (
                owning_loop is not None
                and not owning_loop.is_closed()
                and owning_loop is not force_loop
            ):
                continue
            if writer is not None and transport is not None:
                raw_sock = _extract_raw_socket(transport)
                with contextlib.suppress(OSError, RuntimeError):
                    transport.close()
                if raw_sock is not None and callable(getattr(raw_sock, "close", None)):
                    with contextlib.suppress(OSError, RuntimeError):
                        raw_sock.close()
            if (
                getattr(conn, "_writer", None) is writer
                and getattr(conn, "_reader", None) is reader
            ):
                if writer is not None:
                    conn._writer = None
                conn._reader = None
                closed_connections.append(conn)
        if not closed_connections:
            continue
        if isinstance(connections, list):
            closed_ids = {id(conn) for conn in closed_connections}
            connections[:] = [
                conn for conn in connections if id(conn) not in closed_ids
            ]
        elif isinstance(connections, set):
            connections.difference_update(closed_connections)
        elif len(closed_connections) == len(snapshot):
            connections.clear()


def _close_closed_loop_client(
    client: Redis,
    attrs: tuple[str, ...] = ("_available_connections", "_in_use_connections"),
    force_loop: Union[asyncio.AbstractEventLoop, None] = None,
) -> None:
    """Release sockets held by a Redis client whose event loop is already closed."""
    pool = getattr(client, "connection_pool", None)
    if pool is None:
        return
    _close_connection_pool_sync(pool, attrs=attrs, force_loop=force_loop)
    manager = getattr(pool, "sentinel_manager", None)
    if manager is not None:
        for daemon_client in getattr(manager, "sentinels", ()):
            daemon_pool = getattr(daemon_client, "connection_pool", None)
            if daemon_pool is not None:
                _close_connection_pool_sync(
                    daemon_pool, attrs=attrs, force_loop=force_loop
                )


def _effective_client_loop(
    client: Redis, cached_loop: Union[asyncio.AbstractEventLoop, None]
) -> Union[asyncio.AbstractEventLoop, None]:
    """Prefer the event loop owning *client* connections over *cached_loop*."""
    return _client_owning_loop(client) or cached_loop


def _snapshot_connections(connections: Any) -> list[Any]:
    """Return a point-in-time list snapshot of a pool connection collection."""
    if not isinstance(connections, (set, list, tuple)):
        return []
    for _ in range(16):
        try:
            if isinstance(connections, set):
                return list(connections.copy())
            return list(connections)
        except RuntimeError:
            continue
    return []


def _snapshot_pool_connections(pool: Any) -> list[Any]:
    """Return a consistent snapshot across a pool's available and in-use sets."""
    in_use_1: list[Any] = []
    avail_1: list[Any] = []
    in_use_2: list[Any] = []
    avail_2: list[Any] = []
    for _ in range(16):
        in_use_1 = _snapshot_connections(getattr(pool, "_in_use_connections", None))
        avail_1 = _snapshot_connections(getattr(pool, "_available_connections", None))
        in_use_2 = _snapshot_connections(getattr(pool, "_in_use_connections", None))
        avail_2 = _snapshot_connections(getattr(pool, "_available_connections", None))
        if {id(c) for c in in_use_1} == {id(c) for c in in_use_2} and [
            id(c) for c in avail_1
        ] == [id(c) for c in avail_2]:
            return [*in_use_1, *avail_1]

    seen_ids: set[int] = set()
    combined: list[Any] = []
    for conn in [*in_use_1, *avail_1, *in_use_2, *avail_2]:
        conn_id = id(conn)
        if conn_id not in seen_ids:
            seen_ids.add(conn_id)
            combined.append(conn)
    return combined


def _pop_cached_client(key: CacheKey, expected_client: Redis) -> bool:
    """Remove *key* only if `_client_cache` still maps it to *expected_client*."""
    with _client_cache_lock:
        if isinstance(_client_cache, dict):
            if _client_cache.get(key, _UNSET) is not expected_client:
                return False
            _client_cache.pop(key, None)
            return True
        _client_cache.pop(key, None)
        return True


def _has_pending_in_use_connection(client: Redis) -> bool:
    """Return True if *client* has a checked-out connection with no writer/reader yet."""
    for current_pool in _client_pools(client):
        for conn in _snapshot_connections(
            getattr(current_pool, "_in_use_connections", None)
        ):
            if (
                getattr(conn, "_writer", None) is None
                and getattr(conn, "_reader", None) is None
            ):
                return True
    return False


def _pop_closed_loop_clients() -> list[Redis]:
    """Atomically evict and return cached clients whose owning loop has closed."""
    clients_to_close: list[Redis] = []
    seen_ids: set[int] = set()
    with _client_cache_lock:
        for key, client in list(_client_cache.items()):
            effective_loop = _effective_client_loop(client, key[3])
            if (
                effective_loop is not None
                and effective_loop.is_closed()
                and not _has_pending_in_use_connection(client)
                and _pop_cached_client(key, client)
                and id(client) not in seen_ids
            ):
                seen_ids.add(id(client))
                clients_to_close.append(client)
    return clients_to_close


def _evict_closed_loop_clients() -> None:
    """Evict and close cached clients whose owning event loop has closed."""
    for client in _pop_closed_loop_clients():
        _close_closed_loop_client(client)


def cached(fn: Callable[..., Any]) -> Callable[..., Any]:
    @functools.wraps(fn)
    def cached_fn(*args: Any, **kwargs: Any) -> Redis:
        stale_clients: list[Redis] = []
        try:
            with _client_cache_lock:
                stale_clients = _pop_closed_loop_clients()
                key = (fn, args, tuple(kwargs.items()), _running_loop())
                if key not in _client_cache:
                    _client_cache[key] = fn(*args, **kwargs)
                return _client_cache[key]
        finally:
            for stale_client in stale_clients:
                _close_closed_loop_client(stale_client)

    return cached_fn


async def _shutdown_redis_client(client: Redis) -> None:
    """Disconnect and close a Redis client on its owning event loop."""
    with contextlib.suppress(RedisError, OSError, TimeoutError, RuntimeError):
        await client.connection_pool.disconnect()
    with contextlib.suppress(RedisError, OSError, TimeoutError, RuntimeError):
        await aclose_redis_client(client)


def close_all_cached_connections() -> None:
    """Close all cached Redis connections.

    Sentinel-backed clients hold one extra Redis client per Sentinel daemon, so
    the daemon-aware `aclose_redis_client` is used rather than a bare
    `client.aclose()`.
    """
    loop: Union[asyncio.AbstractEventLoop, None]

    with _client_cache_lock:
        entries = list(_client_cache.items())

    current_loop = _running_loop()

    for key, client in entries:
        _, _, _, loop = key
        effective_loop = _effective_client_loop(client, loop)
        if effective_loop is not None and effective_loop.is_closed():
            if not _has_pending_in_use_connection(client) and _pop_cached_client(
                key, client
            ):
                _close_closed_loop_client(client)
            continue
        if not effective_loop:
            continue
        if effective_loop.is_running() is True:
            if not _pop_cached_client(key, client):
                continue
            coro = _shutdown_redis_client(client)
            try:
                if effective_loop is current_loop:
                    effective_loop.create_task(coro)
                else:
                    future = asyncio.run_coroutine_threadsafe(coro, effective_loop)
                    try:
                        future.result(timeout=5.0)
                    except (
                        TimeoutError,
                        RuntimeError,
                        concurrent.futures.CancelledError,
                    ):
                        if effective_loop.is_closed():
                            _close_closed_loop_client(client)
            except RuntimeError:
                coro.close()
                if effective_loop.is_closed():
                    _close_closed_loop_client(client)
            continue
        effective_loop.run_until_complete(client.connection_pool.disconnect())
        effective_loop.run_until_complete(aclose_redis_client(client))
        _pop_cached_client(key, client)


def _has_in_use_connections(client: Redis) -> bool:
    """Return True if the client's connection pool has checked-out connections."""
    pool = getattr(client, "connection_pool", None)
    if pool is None:
        return False
    in_use = getattr(pool, "_in_use_connections", None)
    return isinstance(in_use, (set, list, tuple)) and bool(in_use)


def _client_pools(client: Redis) -> list[Any]:
    """Return the primary and any Sentinel daemon connection pools for *client*."""
    pool = getattr(client, "connection_pool", None)
    if pool is None:
        return []
    pools = [pool]
    manager = getattr(pool, "sentinel_manager", None)
    if manager is not None:
        for daemon_client in getattr(manager, "sentinels", ()):
            daemon_pool = getattr(daemon_client, "connection_pool", None)
            if daemon_pool is not None:
                pools.append(daemon_pool)
    return pools


def _client_owning_loop(client: Redis) -> Union[asyncio.AbstractEventLoop, None]:
    """Return the event loop owning any connection in *client*'s pool, if known."""
    closed_loop: Union[asyncio.AbstractEventLoop, None] = None
    for current_pool in _client_pools(client):
        for conn in _snapshot_pool_connections(current_pool):
            owning_loop = _conn_owning_loop(conn)
            if owning_loop is not None:
                if not owning_loop.is_closed():
                    return owning_loop
                if closed_loop is None:
                    closed_loop = owning_loop
    return closed_loop


async def clear_cached_clients() -> None:
    """Clear cached Redis clients and the cached messaging settings.

    Closes idle cached clients on the current event loop and releases sockets
    for clients whose event loop has already closed. Clients belonging to other
    active event loops or with in-use connections are left open so concurrent
    operations (such as a blocked `XREADGROUP`) are not interrupted. The
    messaging URL and the publisher defaults are read again on next use.
    """
    # Deferred because `prefect_redis.messaging` imports this module.
    from prefect_redis.messaging import _get_publisher_settings

    _get_redis_messaging_url.cache_clear()
    _get_publisher_settings.cache_clear()

    current_loop = _running_loop()
    with _client_cache_lock:
        entries = list(_client_cache.items())
        _client_cache.clear()

    closed_ids: set[int] = set()
    for (_, _, _, loop), client in entries:
        if id(client) in closed_ids:
            continue
        closed_ids.add(id(client))
        effective_loop = _effective_client_loop(client, loop)
        if effective_loop is not None and effective_loop.is_closed():
            _close_closed_loop_client(client)
        elif effective_loop is not None and effective_loop is not current_loop:
            # Another event loop is still running and may have active
            # operations (e.g. a blocked XREADGROUP) on this client.
            continue
        elif _has_in_use_connections(client):
            # Another task on this event loop is currently using a connection
            # from this pool; disconnect idle connections only.
            pool = getattr(client, "connection_pool", None)
            if pool is not None:
                try:
                    await pool.disconnect(inuse_connections=False)
                except (RedisError, OSError, TimeoutError, RuntimeError):
                    _close_closed_loop_client(
                        client,
                        attrs=("_available_connections",),
                        force_loop=current_loop,
                    )
        else:
            try:
                await aclose_redis_client(client)
            except (RedisError, OSError, TimeoutError, RuntimeError):
                _close_closed_loop_client(client, force_loop=current_loop)


@cached
def get_async_redis_client(
    url: Union[str, None] = None,
    host: Union[str, None] = None,
    port: Union[int, None] = None,
    db: Union[int, None] = None,
    password: Union[str, None] = None,
    username: Union[str, None] = None,
    health_check_interval: Union[int, None] = None,
    decode_responses: bool = True,
    ssl: Union[bool, None] = None,
    socket_timeout: Union[float, None, Any] = _UNSET,
    socket_connect_timeout: Union[float, None, Any] = _UNSET,
    protocol: Union[int, None] = None,
) -> Redis:
    """Retrieves an async Redis client.

    When a `url` is provided (or configured via `PREFECT_REDIS_MESSAGING_URL`)
    the discrete host/port/… arguments are ignored. Standalone URLs are passed
    to `Redis.from_url`; `redis+sentinel://` and `rediss+sentinel://` URLs
    resolve the current master through the listed Sentinel daemons and follow
    failover automatically. URL query options override the settings-derived
    connection defaults. Redis Cluster URLs are detected but intentionally not
    enabled yet.

    Args:
        url: Full Redis URL (e.g. `redis://localhost:6379/0` or
            `redis+sentinel://sentinel-a:26379,sentinel-b:26379/mymaster`).
        host: The host location.
        port: The port to connect to the host with.
        db: The Redis database to interact with.
        password: The password for the redis host
        username: Username for the redis instance
        health_check_interval: Health check interval in seconds.
        decode_responses: Whether to decode binary responses from Redis to
            unicode strings.
        ssl: Whether to use SSL for the connection.
        socket_timeout: Timeout for socket read operations (None = no timeout).
        socket_connect_timeout: Timeout for socket connect (None = no timeout).
        protocol: RESP protocol version (default 2 from settings).

    Returns:
        Redis: a Redis client
    """
    settings = RedisMessagingSettings()

    resolved_socket_timeout = (
        settings.socket_timeout if socket_timeout is _UNSET else socket_timeout
    )
    resolved_socket_connect_timeout = (
        settings.socket_connect_timeout
        if socket_connect_timeout is _UNSET
        else socket_connect_timeout
    )
    resolved_protocol = protocol if protocol is not None else settings.protocol

    url = url or settings.url
    if url:
        if is_cluster_url(url):
            _raise_cluster_not_supported()
        return redis_from_url(
            url,
            asynchronous=True,
            health_check_interval=(
                health_check_interval
                if health_check_interval is not None
                else settings.health_check_interval
            ),
            decode_responses=decode_responses,
            socket_timeout=resolved_socket_timeout,
            socket_connect_timeout=resolved_socket_connect_timeout,
            protocol=resolved_protocol,
        )

    return Redis(
        host=host or settings.host,
        port=port if port is not None else settings.port,
        db=db if db is not None else settings.db,
        password=password or settings.password,
        username=username or settings.username,
        health_check_interval=(
            health_check_interval
            if health_check_interval is not None
            else settings.health_check_interval
        ),
        ssl=ssl if ssl is not None else settings.ssl,
        decode_responses=decode_responses,
        socket_timeout=resolved_socket_timeout,
        socket_connect_timeout=resolved_socket_connect_timeout,
        protocol=resolved_protocol,
    )


@cached
def async_redis_from_settings(
    settings: RedisMessagingSettings, **options: Any
) -> Redis:
    options = {
        "decode_responses": True,
        "socket_timeout": settings.socket_timeout,
        "socket_connect_timeout": settings.socket_connect_timeout,
        "protocol": settings.protocol,
        **options,
    }

    if settings.url:
        if is_cluster_url(settings.url):
            _raise_cluster_not_supported()
        return redis_from_url(
            settings.url,
            asynchronous=True,
            health_check_interval=settings.health_check_interval,
            **options,
        )

    return Redis(
        host=settings.host,
        port=settings.port,
        db=settings.db,
        password=settings.password,
        username=settings.username,
        health_check_interval=settings.health_check_interval,
        ssl=settings.ssl,
        **options,
    )
