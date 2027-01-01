import asyncio
import os
import socket
import threading
import warnings
from unittest.mock import MagicMock, patch

import pytest
import redis.asyncio
from prefect_redis import client as client_mod
from prefect_redis.client import (
    RedisMessagingSettings,
    _client_cache,
    _client_owning_loop,
    _close_connection_pool_sync,
    _evict_closed_loop_clients,
    async_redis_from_settings,
    clear_cached_clients,
    close_all_cached_connections,
    cluster_key_prefix,
    get_async_redis_client,
    is_cluster_url,
    normalize_cluster_url,
    redis_key,
)
from redis.asyncio import Redis
from redis.cluster import key_slot
from redis.exceptions import TimeoutError as RedisTimeoutError


def test_redis_settings_defaults(isolated_redis_db_number: int):
    """Test that RedisSettings has expected defaults"""
    settings = RedisMessagingSettings()
    assert settings.url is None
    assert settings.host == "localhost"
    assert settings.port == 6379
    # Note: we override the db number in the conftest
    # to isolate redis db for xdist workers
    assert settings.db == isolated_redis_db_number
    assert settings.username == "default"
    assert settings.password == ""
    assert settings.health_check_interval == 20
    assert settings.ssl is False


def test_redis_settings_url():
    """Test that url field can be set directly"""
    settings = RedisMessagingSettings(url="redis://myhost:6380/2")
    assert settings.url == "redis://myhost:6380/2"


def test_redis_settings_url_from_env(monkeypatch: pytest.MonkeyPatch):
    """Test that url can be configured via environment variable"""
    monkeypatch.setenv("PREFECT_REDIS_MESSAGING_URL", "redis://envhost:6381/3")
    settings = RedisMessagingSettings()
    assert settings.url == "redis://envhost:6381/3"


def test_cluster_url_detection():
    assert is_cluster_url("redis+cluster://redis.example.com:6379")
    assert is_cluster_url("rediss+cluster://redis.example.com:6379")
    assert not is_cluster_url("redis://redis.example.com:6379")
    assert not is_cluster_url("rediss://redis.example.com:6379")
    assert not is_cluster_url("redis://host,[::1]:6379")


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        (
            "redis+cluster://redis.example.com:6379",
            "redis://redis.example.com:6379",
        ),
        (
            "rediss+cluster://user:pass@redis.example.com:6380/0?protocol=3",
            "rediss://user:pass@redis.example.com:6380/0?protocol=3",
        ),
        (
            "redis://redis.example.com:6379/0",
            "redis://redis.example.com:6379/0",
        ),
    ],
)
def test_normalize_cluster_url(url: str, expected: str):
    assert normalize_cluster_url(url) == expected


def test_cluster_key_prefix_hash_tags_cluster_urls():
    assert (
        cluster_key_prefix(
            "prefect:events", url="redis+cluster://redis.example.com:6379"
        )
        == "{prefect:events}"
    )
    assert (
        cluster_key_prefix(
            "prefect:events", url="rediss+cluster://redis.example.com:6379"
        )
        == "{prefect:events}"
    )
    assert (
        cluster_key_prefix("prefect:events", url="redis://redis.example.com:6379")
        == "prefect:events"
    )


@patch("prefect_redis.client.RedisMessagingSettings")
async def test_cluster_key_prefix_caches_settings_until_clients_are_cleared(
    settings: MagicMock,
):
    settings.return_value.url = None

    assert cluster_key_prefix("prefect:events") == "prefect:events"
    assert cluster_key_prefix("prefect:events") == "prefect:events"
    settings.assert_called_once_with()

    await clear_cached_clients()

    assert cluster_key_prefix("prefect:events") == "prefect:events"
    assert settings.call_count == 2


def test_redis_key_uses_cluster_aware_prefix():
    assert (
        redis_key(
            "prefect:events",
            "stream",
            url="redis+cluster://redis.example.com:6379",
        )
        == "{prefect:events}:stream"
    )
    assert (
        redis_key("prefect:events", "stream", url="redis://redis.example.com:6379")
        == "prefect:events:stream"
    )


def test_cluster_keys_share_hash_slot():
    keys = [
        redis_key(
            "prefect:events",
            suffix,
            url="redis+cluster://redis.example.com:6379",
        )
        for suffix in ["stream", "dlq", "dedupe:abc"]
    ]
    assert len({key_slot(key.encode()) for key in keys}) == 1


def test_redis_settings_url_warns_on_conflicting_fields():
    """When url and discrete fields are both set, warn that discrete fields are ignored"""
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        RedisMessagingSettings(url="redis://myhost:6380/2", host="other-host")

    assert len(caught) == 1
    assert "host" in str(caught[0].message)
    assert "ignored" in str(caught[0].message)


def test_redis_settings_url_no_warning_with_defaults(monkeypatch: pytest.MonkeyPatch):
    """No warning when url is set but discrete fields are all defaults"""
    monkeypatch.delenv("PREFECT_REDIS_MESSAGING_DB", raising=False)
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        RedisMessagingSettings(url="redis://myhost:6380/2")

    assert len(caught) == 0


@pytest.mark.parametrize(
    ("overrides", "expected"),
    [
        ({"ssl": False}, {"ssl": False}),
        ({"port": 0}, {"port": 0}),
        ({"db": 0}, {"db": 0}),
        ({"health_check_interval": 0}, {"health_check_interval": 0}),
    ],
)
def test_get_async_redis_client_preserves_explicit_falsy_overrides(
    monkeypatch: pytest.MonkeyPatch,
    overrides: dict[str, bool | int],
    expected: dict[str, bool | int],
):
    settings = RedisMessagingSettings(
        ssl=True, port=6380, db=1, health_check_interval=30
    )
    redis = MagicMock()
    monkeypatch.setattr("prefect_redis.client.RedisMessagingSettings", lambda: settings)
    monkeypatch.setattr("prefect_redis.client.Redis", redis)
    _client_cache.clear()

    try:
        get_async_redis_client(**overrides)

        for key, value in expected.items():
            assert redis.call_args.kwargs[key] == value
    finally:
        _client_cache.clear()


def test_get_async_redis_client_none_overrides_inherit_settings(
    monkeypatch: pytest.MonkeyPatch,
):
    settings = RedisMessagingSettings(
        ssl=True, port=6380, db=1, health_check_interval=30
    )
    redis = MagicMock()
    monkeypatch.setattr("prefect_redis.client.RedisMessagingSettings", lambda: settings)
    monkeypatch.setattr("prefect_redis.client.Redis", redis)
    _client_cache.clear()

    try:
        get_async_redis_client()

        expected = {
            "ssl": True,
            "port": 6380,
            "db": 1,
            "health_check_interval": 30,
        }
        for key, value in expected.items():
            assert redis.call_args.kwargs[key] == value
    finally:
        _client_cache.clear()


def test_get_async_redis_client_url_preserves_explicit_zero_health_check_interval(
    monkeypatch: pytest.MonkeyPatch,
):
    redis_from_url = MagicMock()
    monkeypatch.setattr("prefect_redis.client.redis_from_url", redis_from_url)
    _client_cache.clear()

    try:
        get_async_redis_client(url="redis://localhost:6379/0", health_check_interval=0)

        assert redis_from_url.call_args.kwargs["health_check_interval"] == 0
    finally:
        _client_cache.clear()


async def test_get_async_redis_client_defaults():
    """Test that get_async_redis_client creates client with default settings"""
    client = get_async_redis_client()
    assert isinstance(client, Redis)
    assert client.connection_pool.connection_kwargs["host"] == "localhost"
    assert client.connection_pool.connection_kwargs["port"] == 6379
    await client.aclose()


async def test_get_async_redis_client_custom_params():
    """Test that get_async_redis_client respects custom parameters"""
    client = get_async_redis_client(
        host="custom.host",
        port=6380,
        db=1,
        username="custom_user",
        password="secret",
    )
    conn_kwargs = client.connection_pool.connection_kwargs
    assert conn_kwargs["host"] == "custom.host"
    assert conn_kwargs["port"] == 6380
    assert conn_kwargs["db"] == 1
    assert conn_kwargs["username"] == "custom_user"
    assert conn_kwargs["password"] == "secret"
    await client.aclose()


async def test_get_async_redis_client_with_url():
    """Test that get_async_redis_client uses from_url when url is provided"""
    client = get_async_redis_client(url="redis://urlhost:6382/4")
    conn_kwargs = client.connection_pool.connection_kwargs
    assert conn_kwargs["host"] == "urlhost"
    assert conn_kwargs["port"] == 6382
    assert conn_kwargs["db"] == 4
    await client.aclose()


async def test_get_async_redis_client_with_cluster_url_raises():
    """Cluster URLs are detected but not enabled until key work is complete."""
    _client_cache.clear()
    with pytest.raises(NotImplementedError, match="Redis Cluster URLs"):
        get_async_redis_client(url="redis+cluster://clusterhost:7000")


async def test_get_async_redis_client_url_with_credentials():
    """Test that Redis URL with embedded credentials works"""
    client = get_async_redis_client(url="redis://myuser:mypass@urlhost:6382/4")
    conn_kwargs = client.connection_pool.connection_kwargs
    assert conn_kwargs["host"] == "urlhost"
    assert conn_kwargs["port"] == 6382
    assert conn_kwargs["db"] == 4
    assert conn_kwargs["username"] == "myuser"
    assert conn_kwargs["password"] == "mypass"
    await client.aclose()


async def test_get_async_redis_client_url_from_settings(
    monkeypatch: pytest.MonkeyPatch,
):
    """Test that url from settings is used when no explicit url param is passed"""
    monkeypatch.setenv("PREFECT_REDIS_MESSAGING_URL", "redis://settingshost:6383/5")
    # Clear cache so the env var is picked up by a fresh RedisMessagingSettings
    _client_cache.clear()
    try:
        client = get_async_redis_client()
        conn_kwargs = client.connection_pool.connection_kwargs
        assert conn_kwargs["host"] == "settingshost"
        assert conn_kwargs["port"] == 6383
        assert conn_kwargs["db"] == 5
        await client.aclose()
    finally:
        # The no-args cache entry now points at the URL-based client.
        # Clear it so subsequent tests (and the autouse redis fixture)
        # get a client matching the real env again.
        _client_cache.clear()


async def test_get_async_redis_client_explicit_url_overrides_settings(
    monkeypatch: pytest.MonkeyPatch,
):
    """Explicit url param takes precedence over PREFECT_REDIS_MESSAGING_URL"""
    monkeypatch.setenv("PREFECT_REDIS_MESSAGING_URL", "redis://settingshost:6383/5")
    client = get_async_redis_client(url="redis://explicithost:6384/6")
    conn_kwargs = client.connection_pool.connection_kwargs
    assert conn_kwargs["host"] == "explicithost"
    assert conn_kwargs["port"] == 6384
    assert conn_kwargs["db"] == 6
    await client.aclose()


async def test_async_redis_from_settings():
    """Test creating Redis client from settings object"""
    settings = RedisMessagingSettings(
        host="settings.host",
        port=6381,
        username="settings_user",
    )
    client = async_redis_from_settings(settings)
    conn_kwargs = client.connection_pool.connection_kwargs
    assert conn_kwargs["host"] == "settings.host"
    assert conn_kwargs["port"] == 6381
    assert conn_kwargs["username"] == "settings_user"
    await client.aclose()


async def test_async_redis_from_settings_with_url():
    """Test creating Redis client from settings with url"""
    settings = RedisMessagingSettings(url="redis://fromurl:6385/7")
    client = async_redis_from_settings(settings)
    conn_kwargs = client.connection_pool.connection_kwargs
    assert conn_kwargs["host"] == "fromurl"
    assert conn_kwargs["port"] == 6385
    assert conn_kwargs["db"] == 7
    await client.aclose()


async def test_async_redis_from_settings_with_cluster_url_raises():
    """Settings URL cluster support is detection-only for now."""
    _client_cache.clear()
    settings = RedisMessagingSettings(url="rediss+cluster://fromurl:6385")
    with pytest.raises(NotImplementedError, match="Redis Cluster URLs"):
        async_redis_from_settings(settings)


def test_redis_settings_connection_defaults():
    """Settings default to socket_timeout=None, socket_connect_timeout=None, protocol=2."""
    settings = RedisMessagingSettings()
    assert settings.socket_timeout is None
    assert settings.socket_connect_timeout is None
    assert settings.protocol == 2


def test_redis_settings_connection_from_env(monkeypatch: pytest.MonkeyPatch):
    """Connection settings can be configured via environment variables."""
    monkeypatch.setenv("PREFECT_REDIS_MESSAGING_SOCKET_TIMEOUT", "10.0")
    monkeypatch.setenv("PREFECT_REDIS_MESSAGING_SOCKET_CONNECT_TIMEOUT", "3.5")
    monkeypatch.setenv("PREFECT_REDIS_MESSAGING_PROTOCOL", "3")
    settings = RedisMessagingSettings()
    assert settings.socket_timeout == 10.0
    assert settings.socket_connect_timeout == 3.5
    assert settings.protocol == 3


async def test_get_async_redis_client_default_socket_timeout():
    """Default clients have socket_timeout=None (no timeout) for redis-py 8 compat."""
    _client_cache.clear()
    client = get_async_redis_client()
    conn_kwargs = client.connection_pool.connection_kwargs
    assert conn_kwargs.get("socket_timeout") is None
    assert conn_kwargs.get("socket_connect_timeout") is None
    await client.aclose()
    _client_cache.clear()


async def test_get_async_redis_client_default_protocol():
    """Default clients use protocol=2 for older Redis/proxy compatibility."""
    _client_cache.clear()
    client = get_async_redis_client()
    conn_kwargs = client.connection_pool.connection_kwargs
    assert conn_kwargs.get("protocol") == 2
    await client.aclose()
    _client_cache.clear()


async def test_get_async_redis_client_explicit_socket_timeout():
    """Explicit socket_timeout overrides the settings default."""
    _client_cache.clear()
    client = get_async_redis_client(socket_timeout=30.0, socket_connect_timeout=5.0)
    conn_kwargs = client.connection_pool.connection_kwargs
    assert conn_kwargs["socket_timeout"] == 30.0
    assert conn_kwargs["socket_connect_timeout"] == 5.0
    await client.aclose()
    _client_cache.clear()


async def test_get_async_redis_client_url_passes_socket_timeout():
    """socket_timeout/protocol are passed through the from_url path."""
    _client_cache.clear()
    client = get_async_redis_client(url="redis://localhost:6379/0")
    conn_kwargs = client.connection_pool.connection_kwargs
    assert conn_kwargs.get("socket_timeout") is None
    assert conn_kwargs.get("socket_connect_timeout") is None
    assert conn_kwargs.get("protocol") == 2
    await client.aclose()
    _client_cache.clear()


async def test_get_async_redis_client_url_query_overrides_keyword_defaults():
    """URL query params override keyword defaults (redis-py from_url behavior)."""
    _client_cache.clear()
    client = get_async_redis_client(
        url="redis://localhost:6379/0?socket_timeout=7&socket_connect_timeout=3"
    )
    conn_kwargs = client.connection_pool.connection_kwargs
    assert conn_kwargs["socket_timeout"] == 7
    assert conn_kwargs["socket_connect_timeout"] == 3
    await client.aclose()
    _client_cache.clear()


async def test_async_redis_from_settings_passes_connection_defaults():
    """async_redis_from_settings passes socket_timeout/protocol from settings."""
    _client_cache.clear()
    settings = RedisMessagingSettings()
    client = async_redis_from_settings(settings)
    conn_kwargs = client.connection_pool.connection_kwargs
    assert conn_kwargs.get("socket_timeout") is None
    assert conn_kwargs.get("socket_connect_timeout") is None
    assert conn_kwargs.get("protocol") == 2
    await client.aclose()
    _client_cache.clear()


async def test_async_redis_from_settings_options_override():
    """Options kwargs override settings defaults in async_redis_from_settings."""
    _client_cache.clear()
    settings = RedisMessagingSettings()
    client = async_redis_from_settings(settings, socket_timeout=15.0, protocol=3)
    conn_kwargs = client.connection_pool.connection_kwargs
    assert conn_kwargs["socket_timeout"] == 15.0
    assert conn_kwargs["protocol"] == 3
    await client.aclose()
    _client_cache.clear()


async def test_async_redis_from_settings_url_with_connection_defaults():
    """async_redis_from_settings with url passes connection defaults."""
    _client_cache.clear()
    settings = RedisMessagingSettings(url="redis://localhost:6379/0")
    client = async_redis_from_settings(settings)
    conn_kwargs = client.connection_pool.connection_kwargs
    assert conn_kwargs.get("socket_timeout") is None
    assert conn_kwargs.get("protocol") == 2
    await client.aclose()
    _client_cache.clear()


@patch("prefect_redis.client._client_cache")
def test_close_all_cached_connections(mock_cache):
    """Test that close_all_cached_connections properly closes all clients"""
    mock_client = MagicMock()
    mock_loop = MagicMock()
    mock_loop.is_closed.return_value = False

    # Mock the coroutines that would be awaited
    mock_loop.run_until_complete.return_value = None

    mock_cache.items.return_value = [((None, None, None, mock_loop), mock_client)]

    close_all_cached_connections()

    # Verify run_until_complete was called twice (for disconnect and close)
    assert mock_loop.run_until_complete.call_count == 2


def test_close_all_cached_connections_closes_sentinel_daemons():
    """A cached Sentinel-backed client holds one Redis client per Sentinel
    daemon; cache teardown must close those too, not just the master client."""
    _client_cache.clear()
    loop = asyncio.new_event_loop()
    try:

        async def build() -> Redis:
            return get_async_redis_client(
                url="redis+sentinel://s1:26379,s2:26379/mymaster"
            )

        client = loop.run_until_complete(build())
        daemons = list(client.connection_pool.sentinel_manager.sentinels)
        assert daemons
        with patch.object(redis.asyncio.Redis, "aclose", autospec=True) as mock_aclose:
            close_all_cached_connections()
        closed = {id(call.args[0]) for call in mock_aclose.call_args_list}
        assert id(client) in closed
        for daemon in daemons:
            assert id(daemon) in closed
    finally:
        _client_cache.clear()
        loop.close()


async def test_clear_cached_clients_closes_active_and_closed_loop_clients():
    """clear_cached_clients must close cached clients rather than orphaning them."""
    _client_cache.clear()
    active_loop = asyncio.get_running_loop()
    closed_loop = asyncio.new_event_loop()
    closed_loop.close()

    active_client = MagicMock(spec=Redis)
    closed_transport = MagicMock()
    closed_sock = MagicMock()
    closed_transport.get_extra_info.return_value = closed_sock
    closed_conn = MagicMock()
    closed_conn._writer = MagicMock(transport=closed_transport)
    closed_client = MagicMock(spec=Redis)
    closed_client.connection_pool = MagicMock(
        _available_connections=[closed_conn],
        _in_use_connections=[],
        sentinel_manager=None,
    )

    _client_cache[(get_async_redis_client, (), (("active", 1),), active_loop)] = (
        active_client
    )
    _client_cache[(get_async_redis_client, (), (("closed", 1),), closed_loop)] = (
        closed_client
    )

    with patch("prefect_redis.client.aclose_redis_client") as mock_aclose:
        await clear_cached_clients()

    mock_aclose.assert_awaited_once_with(active_client)
    closed_transport.close.assert_called_once()
    closed_sock.close.assert_called_once()
    assert closed_client.connection_pool._available_connections == []
    assert len(_client_cache) == 0


def test_close_all_cached_connections_closes_and_evicts_closed_loop_clients():
    """close_all_cached_connections releases sockets and evicts closed-loop entries."""
    _client_cache.clear()
    closed_loop = asyncio.new_event_loop()
    closed_loop.close()

    transport = MagicMock()
    sock = MagicMock()
    transport.get_extra_info.return_value = sock
    conn = MagicMock()
    conn._writer = MagicMock(transport=transport)
    client = MagicMock(spec=Redis)
    client.connection_pool = MagicMock(
        _available_connections=[],
        _in_use_connections=[conn],
        sentinel_manager=None,
    )
    _client_cache[(get_async_redis_client, (), (), closed_loop)] = client

    close_all_cached_connections()

    transport.close.assert_called_once()
    sock.close.assert_called_once()
    assert client.connection_pool._in_use_connections == []
    assert len(_client_cache) == 0


def test_cached_evicts_closed_loop_entries_across_transient_loops():
    """Repeated asyncio.run() calls must not grow _client_cache unbounded."""
    _client_cache.clear()
    transports: list[MagicMock] = []
    socks: list[MagicMock] = []

    def make_fake_client() -> MagicMock:
        transport = MagicMock()
        sock = MagicMock()
        transport.get_extra_info.return_value = sock
        transports.append(transport)
        socks.append(sock)
        conn = MagicMock()
        conn._writer = MagicMock(transport=transport)
        client = MagicMock(spec=Redis)
        client.connection_pool = MagicMock(
            _available_connections=[conn],
            _in_use_connections=[],
            sentinel_manager=None,
        )
        return client

    async def touch() -> None:
        get_async_redis_client(url="redis://localhost:6379/0")

    try:
        with patch(
            "prefect_redis.client.redis_from_url",
            side_effect=lambda *a, **kw: make_fake_client(),
        ):
            for _ in range(5):
                asyncio.run(touch())

        # Only the most recent loop's entry remains until evicted or closed
        assert len(_client_cache) == 1
        # The first 4 closed-loop clients were evicted and their sockets closed
        for t, s in zip(transports[:-1], socks[:-1]):
            t.close.assert_called_once()
            s.close.assert_called_once()

        close_all_cached_connections()
        assert len(_client_cache) == 0
        transports[-1].close.assert_called_once()
        socks[-1].close.assert_called_once()
    finally:
        _client_cache.clear()


def test_close_all_cached_connections_closes_real_transport_socket_after_loop_close():
    """Closing a real StreamWriter after its loop closes must unwrap TransportSocket and close the OS fd."""
    _client_cache.clear()
    s1, s2 = socket.socketpair()

    async def make_writer() -> asyncio.StreamWriter:
        _, writer = await asyncio.open_connection(sock=s1)
        return writer

    loop = asyncio.new_event_loop()
    try:
        writer = loop.run_until_complete(make_writer())
    finally:
        loop.close()

    fd = s1.fileno()
    assert fd != -1

    conn = MagicMock()
    conn._writer = writer
    client = MagicMock(spec=Redis)
    client.connection_pool = MagicMock(
        _available_connections=[conn],
        _in_use_connections=[],
        sentinel_manager=None,
    )
    _client_cache[(get_async_redis_client, (), (), loop)] = client

    try:
        close_all_cached_connections()
        assert len(_client_cache) == 0
        assert s1.fileno() == -1
        with pytest.raises(OSError):
            os.fstat(fd)
    finally:
        _client_cache.clear()
        s1.close()
        s2.close()


async def test_clear_cached_clients_keeps_blocked_xreadgroup_on_other_event_loop_alive():
    """Clearing cached clients from one loop must not break a blocked XREADGROUP on another loop."""
    stream = "test-clear-cache-cross-loop-stream"
    group = "test-clear-cache-cross-loop-group"
    read_started = threading.Event()
    result: dict[str, object] = {}

    def run_reader_loop() -> None:
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)

        async def reader() -> None:
            other_client = get_async_redis_client()
            await other_client.xgroup_create(stream, group, id="0", mkstream=True)

            read_task = asyncio.create_task(
                other_client.xreadgroup(
                    groupname=group,
                    consumername="other-consumer",
                    streams={stream: ">"},
                    count=1,
                    block=5000,
                )
            )
            while not other_client.connection_pool._in_use_connections:
                await asyncio.sleep(0.01)
            read_started.set()

            try:
                result["entries"] = await read_task
            except BaseException as exc:
                result["error"] = exc
            finally:
                await other_client.aclose()

        try:
            loop.run_until_complete(reader())
        finally:
            loop.close()

    thread = threading.Thread(target=run_reader_loop, daemon=True)
    thread.start()
    assert read_started.wait(timeout=5.0), "Blocked XREADGROUP did not start in time"

    # Simulate another consumer reconnecting on a different event loop.
    await clear_cached_clients()
    assert len(_client_cache) == 0

    publisher_client = get_async_redis_client()
    await publisher_client.xadd(stream, {"payload": "still-alive"})

    await asyncio.to_thread(thread.join, 5.0)
    assert not thread.is_alive(), "Background XREADGROUP thread did not finish"
    assert "error" not in result, f"Blocked XREADGROUP failed: {result.get('error')!r}"
    entries = result["entries"]
    assert isinstance(entries, list) and len(entries) == 1
    assert entries[0][1][0][1] == {"payload": "still-alive"}


async def test_clear_cached_clients_keeps_blocked_xreadgroup_on_same_event_loop_alive():
    """Clearing cached clients must not break a blocked XREADGROUP sharing the same event loop."""
    stream = "test-clear-cache-same-loop-stream"
    group = "test-clear-cache-same-loop-group"

    client = get_async_redis_client()
    await client.xgroup_create(stream, group, id="0", mkstream=True)

    read_task = asyncio.create_task(
        client.xreadgroup(
            groupname=group,
            consumername="same-loop-consumer",
            streams={stream: ">"},
            count=1,
            block=5000,
        )
    )
    while not client.connection_pool._in_use_connections:
        await asyncio.sleep(0.01)

    await clear_cached_clients()
    assert len(_client_cache) == 0

    publisher_client = get_async_redis_client()
    assert publisher_client is not client
    await publisher_client.xadd(stream, {"payload": "same-loop-alive"})

    entries = await asyncio.wait_for(read_task, timeout=5.0)
    assert len(entries) == 1
    assert entries[0][1][0][1] == {"payload": "same-loop-alive"}
    await client.aclose()


def test_clear_cached_clients_handles_loopless_client_after_loop_close():
    """A client cached synchronously (loop=None) and used on a closed loop must close cleanly."""
    _client_cache.clear()
    try:
        client = get_async_redis_client()
        assert asyncio.run(client.ping()) is True
        assert len(client.connection_pool._available_connections) == 1

        asyncio.run(clear_cached_clients())
        assert len(_client_cache) == 0
        assert client.connection_pool._available_connections == []
    finally:
        _client_cache.clear()


def test_cached_eviction_uses_owning_loop_when_construction_loop_is_closed():
    """A client constructed in a closed loop but connected on a running loop must stay open."""
    _client_cache.clear()
    s1, s2 = socket.socketpair()
    ready = threading.Event()
    release = threading.Event()
    read_result: dict[str, object] = {}

    loop_a = asyncio.new_event_loop()
    try:
        conn = MagicMock()
        conn._writer = None
        client = MagicMock(spec=Redis)
        client.connection_pool = MagicMock(
            _available_connections=[],
            _in_use_connections=[conn],
            sentinel_manager=None,
        )
        key = (get_async_redis_client, ("owning-loop-evict",), (), loop_a)
        _client_cache[key] = client
    finally:
        loop_a.close()

    def run_owner_loop() -> None:
        loop_b = asyncio.new_event_loop()
        asyncio.set_event_loop(loop_b)

        async def hold_connection() -> None:
            reader, writer = await asyncio.open_connection(sock=s1)
            conn._writer = writer
            ready.set()
            try:
                read_result["data"] = await asyncio.wait_for(
                    reader.read(1), timeout=5.0
                )
                while not release.is_set():
                    await asyncio.sleep(0.01)
            finally:
                writer.close()

        try:
            loop_b.run_until_complete(hold_connection())
        finally:
            loop_b.close()

    thread = threading.Thread(target=run_owner_loop, daemon=True)
    thread.start()
    try:
        assert ready.wait(timeout=5.0), "Owner loop did not connect in time"

        # Calling cached() from outside loop_b must NOT evict or close live loop_b socket.
        get_async_redis_client(url="redis://localhost:6379/0")
        assert key in _client_cache
        assert s1.fileno() != -1

        s2.sendall(b"k")
        release.set()
        thread.join(timeout=5.0)
        assert not thread.is_alive()
        assert read_result.get("data") == b"k"

        # Once loop_b itself closes, cached() now evicts and closes the stale entry.
        get_async_redis_client(url="redis://localhost:6379/0")
        assert key not in _client_cache
        assert s1.fileno() == -1
    finally:
        release.set()
        _client_cache.clear()
        s1.close()
        s2.close()


async def test_clear_cached_clients_respects_owning_loop_over_closed_construction_loop():
    """clear_cached_clients must check the connection's owning loop even for non-None cache keys."""
    _client_cache.clear()
    s1, s2 = socket.socketpair()
    ready = threading.Event()
    release = threading.Event()
    read_result: dict[str, object] = {}

    loop_a = asyncio.new_event_loop()
    loop_a.close()

    conn = MagicMock()
    conn._writer = None
    client = MagicMock(spec=Redis)
    client.connection_pool = MagicMock(
        _available_connections=[],
        _in_use_connections=[conn],
        sentinel_manager=None,
    )
    key = (get_async_redis_client, ("owning-loop-clear",), (), loop_a)
    _client_cache[key] = client

    def run_owner_loop() -> None:
        loop_b = asyncio.new_event_loop()
        asyncio.set_event_loop(loop_b)

        async def hold_connection() -> None:
            reader, writer = await asyncio.open_connection(sock=s1)
            conn._writer = writer
            ready.set()
            try:
                read_result["data"] = await asyncio.wait_for(
                    reader.read(1), timeout=5.0
                )
                while not release.is_set():
                    await asyncio.sleep(0.01)
            finally:
                writer.close()

        try:
            loop_b.run_until_complete(hold_connection())
        finally:
            loop_b.close()

    thread = threading.Thread(target=run_owner_loop, daemon=True)
    thread.start()
    try:
        assert ready.wait(timeout=5.0), "Owner loop did not connect in time"

        # Clearing cache from current loop must skip loop_b's active client instead of closing it.
        await clear_cached_clients()
        assert len(_client_cache) == 0
        assert s1.fileno() != -1

        s2.sendall(b"m")
        release.set()
        await asyncio.to_thread(thread.join, 5.0)
        assert not thread.is_alive()
        assert read_result.get("data") == b"m"
    finally:
        release.set()
        _client_cache.clear()
        s1.close()
        s2.close()


def test_evict_closed_loop_clients_skips_concurrently_replaced_loopless_client():
    """Eviction must not pop or close a replacement client inserted under the same key."""
    _client_cache.clear()
    s1, s2 = socket.socketpair()
    ready = threading.Event()
    release = threading.Event()
    read_result: dict[str, object] = {}

    class SwitchingLoop(asyncio.AbstractEventLoop):
        def __init__(self, on_is_closed) -> None:
            self._on_is_closed = on_is_closed

        def is_closed(self) -> bool:
            self._on_is_closed()
            return True

    replacement_conn = MagicMock()
    replacement_conn._writer = None
    replacement_client = MagicMock(spec=Redis)
    replacement_client.connection_pool = MagicMock(
        _available_connections=[],
        _in_use_connections=[replacement_conn],
        sentinel_manager=None,
    )

    def run_replacement_loop() -> None:
        loop_b = asyncio.new_event_loop()
        asyncio.set_event_loop(loop_b)

        async def hold_connection() -> None:
            reader, writer = await asyncio.open_connection(sock=s1)
            replacement_conn._writer = writer
            ready.set()
            try:
                read_result["data"] = await asyncio.wait_for(
                    reader.read(1), timeout=5.0
                )
                while not release.is_set():
                    await asyncio.sleep(0.01)
            finally:
                writer.close()

        try:
            loop_b.run_until_complete(hold_connection())
        finally:
            loop_b.close()

    key = (get_async_redis_client, ("loopless-replacement-race",), (), None)

    def swap_cache_entry() -> None:
        _client_cache[key] = replacement_client

    stale_conn = MagicMock()
    stale_conn._writer = MagicMock(
        _loop=SwitchingLoop(swap_cache_entry), transport=None
    )
    stale_client = MagicMock(spec=Redis)
    stale_client.connection_pool = MagicMock(
        _available_connections=[stale_conn],
        _in_use_connections=[],
        sentinel_manager=None,
    )

    thread = threading.Thread(target=run_replacement_loop, daemon=True)
    thread.start()
    try:
        assert ready.wait(timeout=5.0), "Replacement owner loop did not connect in time"
        _client_cache[key] = stale_client

        # Simulates another thread evicting stale_client and caching replacement_client
        # under the same loop=None key between inspection and removal.
        _evict_closed_loop_clients()

        assert _client_cache.get(key) is replacement_client
        assert s1.fileno() != -1

        s2.sendall(b"r")
        release.set()
        thread.join(timeout=5.0)
        assert not thread.is_alive()
        assert read_result.get("data") == b"r"
    finally:
        release.set()
        _client_cache.clear()
        s1.close()
        s2.close()


def test_client_owning_loop_snapshots_mutating_in_use_connections():
    """Inspecting pool connection sets must tolerate concurrent check-in/check-out mutations."""
    in_use: set[object] = set()

    class MutatingConn:
        def __init__(self) -> None:
            self._mutated = False
            self._writer_val = None

        @property
        def _writer(self) -> object:
            if not self._mutated:
                self._mutated = True
                in_use.add(object())
            return self._writer_val

    in_use.add(MutatingConn())
    in_use.add(object())

    client = MagicMock(spec=Redis)
    client.connection_pool = MagicMock(
        _in_use_connections=in_use,
        _available_connections=[],
        sentinel_manager=None,
    )

    _client_cache.clear()
    _client_cache[(get_async_redis_client, ("mutating-set",), (), None)] = client
    try:
        assert _client_owning_loop(client) is None
        get_async_redis_client(url="redis://localhost:6379/0")
    finally:
        _client_cache.clear()


def test_cached_closes_evicted_clients_when_factory_raises():
    """Evicted stale clients must still be closed if replacement construction raises."""
    _client_cache.clear()
    s1, s2 = socket.socketpair()

    async def make_writer() -> asyncio.StreamWriter:
        _, writer = await asyncio.open_connection(sock=s1)
        return writer

    closed_loop = asyncio.new_event_loop()
    try:
        writer = closed_loop.run_until_complete(make_writer())
    finally:
        closed_loop.close()

    stale_conn = MagicMock()
    stale_conn._writer = writer
    stale_client = MagicMock(spec=Redis)
    stale_client.connection_pool = MagicMock(
        _available_connections=[stale_conn],
        _in_use_connections=[],
        sentinel_manager=None,
    )
    stale_key = (get_async_redis_client, ("stale-before-error",), (), closed_loop)
    _client_cache[stale_key] = stale_client

    try:
        with pytest.raises(NotImplementedError):
            get_async_redis_client(url="redis+cluster://localhost:6379/0")

        assert stale_key not in _client_cache
        assert s1.fileno() == -1
    finally:
        _client_cache.clear()
        s1.close()
        s2.close()


def test_evict_closed_loop_clients_survives_concurrent_checkout_snapshot():
    """Ownership lookup must not miss a live connection moved from available to in-use."""
    _client_cache.clear()
    s1, s2 = socket.socketpair()
    ready = threading.Event()
    release = threading.Event()
    read_result: dict[str, object] = {}

    closed_loop = asyncio.new_event_loop()
    closed_loop.close()

    conn = MagicMock()
    conn._writer = None

    class CheckoutRacingPool:
        def __init__(self) -> None:
            self._avail = [conn]
            self._in_use: set[object] = set()
            self.sentinel_manager = None
            self._moved_on_read = False

        @property
        def _in_use_connections(self) -> set[object]:
            return self._in_use

        @property
        def _available_connections(self) -> list[object]:
            if not self._moved_on_read:
                # Simulate ConnectionPool.get_available_connection() moving the
                # connection out of _available_connections into _in_use_connections
                # between the _in_use_connections and _available_connections reads.
                self._moved_on_read = True
                moved = self._avail.pop()
                self._in_use.add(moved)
            return self._avail

    client = MagicMock(spec=Redis)
    client.connection_pool = CheckoutRacingPool()
    key = (get_async_redis_client, ("checkout-race",), (), closed_loop)

    def run_owner_loop() -> None:
        loop_b = asyncio.new_event_loop()
        asyncio.set_event_loop(loop_b)

        async def hold_connection() -> None:
            reader, writer = await asyncio.open_connection(sock=s1)
            conn._writer = writer
            ready.set()
            try:
                read_result["data"] = await asyncio.wait_for(
                    reader.read(1), timeout=5.0
                )
                while not release.is_set():
                    await asyncio.sleep(0.01)
            finally:
                writer.close()

        try:
            loop_b.run_until_complete(hold_connection())
        finally:
            loop_b.close()

    thread = threading.Thread(target=run_owner_loop, daemon=True)
    thread.start()
    try:
        assert ready.wait(timeout=5.0), "Owner loop did not connect in time"
        _client_cache[key] = client

        _evict_closed_loop_clients()

        assert key in _client_cache
        assert s1.fileno() != -1

        s2.sendall(b"x")
        release.set()
        thread.join(timeout=5.0)
        assert not thread.is_alive()
        assert read_result.get("data") == b"x"
    finally:
        release.set()
        _client_cache.clear()
        s1.close()
        s2.close()


async def test_clear_cached_clients_handles_disconnect_timeout_without_aborting():
    """Recoverable disconnect errors must not abort Consumer reconnect cleanup."""
    _client_cache.clear()
    active_loop = asyncio.get_running_loop()

    in_use_transport = MagicMock()
    in_use_conn = MagicMock()
    in_use_conn._writer = MagicMock(_loop=active_loop, transport=in_use_transport)
    idle_transport = MagicMock()
    idle_conn = MagicMock()
    idle_conn._writer = MagicMock(_loop=active_loop, transport=idle_transport)
    in_use_client = MagicMock(spec=Redis)
    in_use_client.connection_pool = MagicMock(
        _in_use_connections=[in_use_conn],
        _available_connections=[idle_conn],
        sentinel_manager=None,
    )

    async def timeout_disconnect(inuse_connections: bool = True) -> None:
        raise RedisTimeoutError("idle disconnect timed out")

    in_use_client.connection_pool.disconnect = timeout_disconnect

    stalled_transport = MagicMock()
    stalled_conn = MagicMock()
    stalled_conn._writer = MagicMock(_loop=active_loop, transport=stalled_transport)
    timeout_client = MagicMock(spec=Redis)
    timeout_client.connection_pool = MagicMock(
        _in_use_connections=[],
        _available_connections=[stalled_conn],
        sentinel_manager=None,
    )

    healthy_client = MagicMock(spec=Redis)
    healthy_client.connection_pool = MagicMock(
        _in_use_connections=[],
        _available_connections=[],
        sentinel_manager=None,
    )

    _client_cache[(get_async_redis_client, ("in-use-timeout",), (), active_loop)] = (
        in_use_client
    )
    _client_cache[(get_async_redis_client, ("close-timeout",), (), active_loop)] = (
        timeout_client
    )
    _client_cache[(get_async_redis_client, ("healthy-after",), (), active_loop)] = (
        healthy_client
    )

    closed: list[object] = []

    async def fake_aclose(client: Redis) -> None:
        if client is timeout_client:
            raise RedisTimeoutError("aclose timed out")
        closed.append(client)

    try:
        with patch("prefect_redis.client.aclose_redis_client", side_effect=fake_aclose):
            await clear_cached_clients()

        assert len(_client_cache) == 0
        assert in_use_client.connection_pool._in_use_connections == [in_use_conn]
        in_use_transport.close.assert_not_called()
        idle_transport.close.assert_called_once()
        stalled_transport.close.assert_called_once()
        assert healthy_client in closed
    finally:
        _client_cache.clear()


@pytest.mark.skipif(
    not hasattr(os, "register_at_fork"),
    reason="POSIX os.register_at_fork is required",
)
def test_client_cache_lock_resets_after_fork_in_child():
    """Forked children must not inherit _client_cache_lock held by another thread."""
    locked = threading.Event()
    release = threading.Event()

    def hold_lock() -> None:
        with client_mod._client_cache_lock:
            locked.set()
            release.wait(timeout=5.0)

    thread = threading.Thread(target=hold_lock, daemon=True)
    thread.start()
    try:
        assert locked.wait(timeout=5.0), "Parent thread did not acquire lock in time"
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", DeprecationWarning)
            pid = os.fork()
        if pid == 0:
            acquired = client_mod._client_cache_lock.acquire(blocking=False)
            if acquired:
                client_mod._client_cache_lock.release()
                os._exit(0)
            os._exit(1)
        _, status = os.waitpid(pid, 0)
        assert os.WIFEXITED(status) and os.WEXITSTATUS(status) == 0
    finally:
        release.set()
        thread.join(timeout=5.0)


def test_close_connection_pool_sync_preserves_concurrently_reconnected_writer():
    """Closing a closed-loop writer must not close or erase a live replacement writer."""
    old_s1, old_s2 = socket.socketpair()
    live_s1, live_s2 = socket.socketpair()
    old_s1.setblocking(False)
    live_s1.setblocking(False)

    old_loop = asyncio.new_event_loop()
    try:
        old_reader, old_writer = old_loop.run_until_complete(
            asyncio.open_connection(sock=old_s1)
        )
    finally:
        old_loop.close()

    ready = threading.Event()
    release = threading.Event()
    live_holder: dict[str, object] = {}
    read_result: dict[str, bytes] = {}

    def run_live_loop() -> None:
        live_loop = asyncio.new_event_loop()
        asyncio.set_event_loop(live_loop)

        async def hold_live_connection() -> None:
            live_reader, live_writer = await asyncio.open_connection(sock=live_s1)
            live_holder["reader"] = live_reader
            live_holder["writer"] = live_writer
            ready.set()
            try:
                read_result["data"] = await asyncio.wait_for(
                    live_reader.read(1), timeout=5.0
                )
                while not release.is_set():
                    await asyncio.sleep(0.01)
            finally:
                live_writer.close()

        try:
            live_loop.run_until_complete(hold_live_connection())
        finally:
            live_loop.close()

    thread = threading.Thread(target=run_live_loop, daemon=True)
    thread.start()
    try:
        assert ready.wait(timeout=5.0), "Live loop did not connect in time"
        live_reader = live_holder["reader"]
        live_writer = live_holder["writer"]

        class ReconnectingConn:
            def __init__(self) -> None:
                self._reads = 0
                self._current_writer: object = old_writer
                self._reader: object = old_reader

            @property
            def _writer(self) -> object:
                self._reads += 1
                if self._reads == 1:
                    # Simulate concurrent reconnect right after first _writer read
                    self._current_writer = live_writer
                    self._reader = live_reader
                    return old_writer
                return self._current_writer

            @_writer.setter
            def _writer(self, value: object) -> None:
                self._current_writer = value

        conn = ReconnectingConn()
        pool = MagicMock(
            _available_connections=[conn],
            _in_use_connections=[],
        )

        _close_connection_pool_sync(pool)

        # Old writer was closed, while live replacement writer/reader and pool entry survive
        assert old_s1.fileno() == -1
        assert live_s1.fileno() != -1
        assert conn._current_writer is live_writer
        assert conn._reader is live_reader
        assert conn in pool._available_connections

        live_s2.sendall(b"k")
        release.set()
        thread.join(timeout=5.0)
        assert not thread.is_alive()
        assert read_result.get("data") == b"k"
    finally:
        release.set()
        old_s1.close()
        old_s2.close()
        live_s1.close()
        live_s2.close()


def test_evict_closed_loop_clients_defers_pending_in_use_connection() -> None:
    """Clients with checked-out connections still connecting (_writer=_reader=None)
    must not be evicted or stripped from _in_use_connections while owner is unknown."""
    closed_loop = asyncio.new_event_loop()
    closed_loop.close()

    pending_conn = MagicMock(_reader=None, _writer=None)
    pool = MagicMock(
        _available_connections=[],
        _in_use_connections={pending_conn},
        sentinel_manager=None,
    )
    client = MagicMock(connection_pool=pool)

    _client_cache.clear()
    key = (get_async_redis_client, (), (), closed_loop)
    _client_cache[key] = client
    try:
        _evict_closed_loop_clients()
        assert key in _client_cache
        assert pending_conn in pool._in_use_connections

        _close_connection_pool_sync(pool)
        assert pending_conn in pool._in_use_connections
    finally:
        _client_cache.clear()


def test_close_all_cached_connections_handles_running_background_owner_loop() -> None:
    """close_all_cached_connections() schedules shutdown on an already-running
    background owner loop instead of raising RuntimeError and continues processing
    subsequent cache entries."""
    s1, s2 = socket.socketpair()
    ready = threading.Event()
    stop_loop = threading.Event()
    holder: dict[str, object] = {}
    disconnected = threading.Event()
    closed = threading.Event()

    def run_bg_loop() -> None:
        bg_loop = asyncio.new_event_loop()
        asyncio.set_event_loop(bg_loop)

        async def hold() -> None:
            reader, writer = await asyncio.open_connection(sock=s1)
            holder["loop"] = bg_loop
            holder["reader"] = reader
            holder["writer"] = writer
            ready.set()
            while not stop_loop.is_set():
                await asyncio.sleep(0.01)

        try:
            bg_loop.run_until_complete(hold())
        finally:
            bg_loop.close()

    thread = threading.Thread(target=run_bg_loop, daemon=True)
    thread.start()
    try:
        assert ready.wait(timeout=5.0), "Background loop did not connect in time"

        conn = MagicMock(_reader=holder["reader"], _writer=holder["writer"])

        async def fake_disconnect() -> None:
            holder["writer"].close()
            disconnected.set()

        async def fake_aclose() -> None:
            closed.set()

        bg_pool = MagicMock(
            _available_connections=[conn],
            _in_use_connections=set(),
            sentinel_manager=None,
        )
        bg_pool.disconnect = fake_disconnect
        bg_client = MagicMock(connection_pool=bg_pool)
        bg_client.aclose = fake_aclose

        # Second entry on a closed loop to verify subsequent entries are still processed
        closed_loop = asyncio.new_event_loop()
        closed_loop.close()
        second_pool = MagicMock(
            _available_connections=[],
            _in_use_connections=set(),
            sentinel_manager=None,
        )
        second_client = MagicMock(connection_pool=second_pool)

        _client_cache.clear()
        key_bg = (get_async_redis_client, ("bg",), (), None)
        key_second = (get_async_redis_client, ("second",), (), closed_loop)
        _client_cache[key_bg] = bg_client
        _client_cache[key_second] = second_client

        close_all_cached_connections()

        assert disconnected.is_set()
        assert closed.is_set()
        assert key_bg not in _client_cache
        assert key_second not in _client_cache
    finally:
        stop_loop.set()
        thread.join(timeout=5.0)
        _client_cache.clear()
        s1.close()
        s2.close()


def test_close_all_cached_connections_handles_cancelled_owner_loop_shutdown() -> None:
    """When a background asyncio.run() loop exits and cancels the scheduled
    _shutdown_redis_client() task, close_all_cached_connections() must swallow
    concurrent.futures.CancelledError, finalize closed-loop socket cleanup, and
    still process remaining cache entries."""
    s1, s2 = socket.socketpair()
    ready = threading.Event()
    finish_loop = threading.Event()
    holder: dict[str, object] = {}

    def run_bg() -> None:
        async def main() -> None:
            reader, writer = await asyncio.open_connection(sock=s1)
            holder["reader"] = reader
            holder["writer"] = writer
            ready.set()
            while not finish_loop.is_set():
                await asyncio.sleep(0.01)

        asyncio.run(main())

    thread = threading.Thread(target=run_bg, daemon=True)
    thread.start()
    try:
        assert ready.wait(timeout=5.0)
        conn = MagicMock(_reader=holder["reader"], _writer=holder["writer"])

        async def slow_disconnect() -> None:
            finish_loop.set()
            await asyncio.sleep(10.0)

        bg_pool = MagicMock(
            _available_connections=[conn],
            _in_use_connections=set(),
            sentinel_manager=None,
        )
        bg_pool.disconnect = slow_disconnect
        bg_client = MagicMock(connection_pool=bg_pool)

        closed_loop = asyncio.new_event_loop()
        closed_loop.close()
        second_pool = MagicMock(
            _available_connections=[],
            _in_use_connections=set(),
            sentinel_manager=None,
        )
        second_client = MagicMock(connection_pool=second_pool)

        _client_cache.clear()
        key_bg = (get_async_redis_client, ("bg-cancel",), (), None)
        key_second = (get_async_redis_client, ("second-cancel",), (), closed_loop)
        _client_cache[key_bg] = bg_client
        _client_cache[key_second] = second_client

        close_all_cached_connections()
        thread.join(timeout=5.0)

        assert key_bg not in _client_cache
        assert key_second not in _client_cache
    finally:
        finish_loop.set()
        thread.join(timeout=5.0)
        _client_cache.clear()
        s1.close()
        s2.close()
