import asyncio
import json
import os
import uuid
from datetime import datetime, timedelta, timezone
from functools import partial
from typing import AsyncGenerator, Generator, Optional
from unittest.mock import patch

import anyio
import pytest
from prefect_redis.client import _client_cache, clear_cached_clients
from prefect_redis.messaging import (
    Cache,
    Consumer,
    Message,
    Publisher,
    RedisMessagingConsumerSettings,
    RedisMessagingPublisherSettings,
    RedisStreamsMessage,
    StopConsumer,
    _cleanup_empty_consumer_groups,
    _deduplication_key,
    _dlq_key,
    _dlq_message_key,
    _ephemeral_readers_key,
    _stream_key,
    _trim_stream_to_lowest_delivered_id,
)
from prefect_redis.messaging import (
    ephemeral_subscription as redis_ephemeral_subscription,
)
from redis.asyncio import Redis, RedisCluster
from redis.cluster import key_slot
from redis.exceptions import ConnectionError as RedisConnectionError

from prefect.server.events import Event
from prefect.server.events.clients import PrefectServerEventsClient
from prefect.server.events.messaging import EventPublisher
from prefect.server.events.schemas.events import ReceivedEvent, Resource
from prefect.server.utilities.messaging import (
    create_cache,
    create_consumer,
    create_publisher,
    ephemeral_subscription,
)
from prefect.settings import (
    PREFECT_MESSAGING_BROKER,
    PREFECT_MESSAGING_CACHE,
    temporary_settings,
)


def pytest_generate_tests(metafunc: pytest.Metafunc):
    if "broker_module_name" in metafunc.fixturenames:
        metafunc.parametrize(
            "broker_module_name",
            ["prefect_redis.messaging"],
        )

    if "cache_name" in metafunc.fixturenames:
        metafunc.parametrize(
            "cache_name",
            ["prefect_redis.messaging"],
        )


@pytest.fixture
def broker(broker_module_name: str) -> Generator[str, None, None]:
    """Configure the broker for testing."""
    with temporary_settings(updates={PREFECT_MESSAGING_BROKER: broker_module_name}):
        yield broker_module_name


@pytest.fixture
def configured_cache(cache_name: str) -> Generator[str, None, None]:
    """Configure the cache for testing."""
    with temporary_settings(updates={PREFECT_MESSAGING_CACHE: cache_name}):
        yield cache_name


@pytest.fixture
async def cache(configured_cache: str) -> AsyncGenerator[Cache, None]:
    """Create a cache instance for testing."""
    cache = create_cache()
    await cache.clear_recently_seen_messages()
    yield cache
    await cache.clear_recently_seen_messages()


@pytest.fixture
async def publisher(broker: str, cache: Cache) -> Publisher:
    """Create a publisher instance for testing."""
    return create_publisher("message-tests", cache=cache)


@pytest.fixture
async def consumer(broker: str) -> Consumer:
    """Create a consumer instance for testing."""
    return create_consumer("message-tests")


@pytest.fixture
async def consumer_a(consumer: Consumer) -> Consumer:
    """Create a consumer instance for testing."""
    return consumer


@pytest.fixture
async def consumer_b(broker: str) -> Consumer:
    """Create a second consumer instance for testing."""
    return create_consumer("message-tests")


@pytest.fixture
def deduplicating_publisher(broker: str, cache: Cache) -> Publisher:
    """Create a publisher that deduplicates messages."""
    return create_publisher("message-tests", cache, deduplicate_by="my-message-id")


async def drain_one(consumer: Consumer) -> Optional[Message]:
    """Utility function to drain one message from a consumer."""
    captured_messages: list[Message] = []

    async def handler(message: Message):
        captured_messages.append(message)
        raise StopConsumer(ack=False)

    with anyio.move_on_after(1.0):  # Reasonable timeout for tests
        await consumer.run(handler)

    return captured_messages[0] if captured_messages else None


def test_messaging_keys_share_cluster_hash_slot(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv(
        "PREFECT_REDIS_MESSAGING_URL", "redis+cluster://redis.example.com:6379"
    )

    topic = "message-tests"
    stream_key = _stream_key(topic)
    dlq_message_key = _dlq_message_key(topic)
    ephemeral_readers_key = _ephemeral_readers_key(stream_key)
    keys = [
        stream_key,
        _deduplication_key(topic, "dedupe-id"),
        _dlq_key(topic),
        dlq_message_key,
        ephemeral_readers_key,
    ]

    assert keys[:3] == [
        "{message:message-tests}:stream",
        "{message:message-tests}:dedupe:dedupe-id",
        "{message:message-tests}:dlq",
    ]
    assert dlq_message_key.startswith("{message:message-tests}:dlq:")
    assert ephemeral_readers_key == "{message:message-tests}:stream:ephemeral-readers"
    assert len({key_slot(key.encode()) for key in keys}) == 1


def test_messaging_keys_preserve_standalone_names(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.delenv("PREFECT_REDIS_MESSAGING_URL", raising=False)

    topic = "message-tests"
    assert _stream_key(topic) == topic
    assert _deduplication_key(topic, "dedupe-id") == "message:message-tests:dedupe-id"
    assert _dlq_key(topic) == "dlq"
    assert _dlq_message_key(topic).startswith("dlq:")
    assert (
        _ephemeral_readers_key(_stream_key(topic))
        == f"prefect:ephemeral-readers:{topic}"
    )


@pytest.mark.skipif(
    not os.environ.get("PREFECT_REDIS_CLUSTER_TEST_URL"),
    reason="requires PREFECT_REDIS_CLUSTER_TEST_URL",
)
async def test_messaging_runs_against_real_redis_cluster(
    monkeypatch: pytest.MonkeyPatch,
):
    cluster_url = os.environ["PREFECT_REDIS_CLUSTER_TEST_URL"]
    client_url = cluster_url.replace("redis+cluster://", "redis://", 1).replace(
        "rediss+cluster://", "rediss://", 1
    )
    settings_url = cluster_url
    if settings_url.startswith("redis://"):
        settings_url = settings_url.replace("redis://", "redis+cluster://", 1)
    elif settings_url.startswith("rediss://"):
        settings_url = settings_url.replace("rediss://", "rediss+cluster://", 1)

    redis_client = RedisCluster.from_url(client_url, decode_responses=True)
    await redis_client.flushall()
    try:
        monkeypatch.setenv("PREFECT_REDIS_MESSAGING_URL", settings_url)
        monkeypatch.setattr(
            "prefect_redis.messaging.get_async_redis_client",
            lambda: redis_client,
        )

        topic = f"cluster-message-tests-{uuid.uuid4()}"
        cache = Cache(topic=topic)
        publisher = Publisher(
            topic,
            cache=cache,
            deduplicate_by="message-id",
            batch_size=1,
            publish_every=None,
        )
        consumer = Consumer(topic, group=f"group-{uuid.uuid4()}")
        captured_messages: list[Message] = []

        async def handler(message: Message):
            captured_messages.append(message)
            raise StopConsumer(ack=True)

        async with publisher as p:
            await p.publish_data(b"hello", {"message-id": "A"})
            await p.publish_data(b"duplicate", {"message-id": "A"})

        await consumer.run(handler)

        assert [message.data for message in captured_messages] == ["hello"]
        assert await redis_client.xlen(_stream_key(topic)) == 1
        assert await redis_client.scard(_dlq_key(topic)) == 0

        failed_message = RedisStreamsMessage(
            data="failed",
            attributes={"message-id": "B"},
            acker=lambda: asyncio.sleep(0),
        )
        await consumer._send_to_dlq(failed_message, retry_count=4)

        dlq_message_ids = await redis_client.smembers(_dlq_key(topic))
        assert len(dlq_message_ids) == 1
        dlq_message_key = next(iter(dlq_message_ids))
        assert dlq_message_key.startswith(f"{{message:{topic}}}:dlq:")
        dlq_data = await redis_client.hget(dlq_message_key, "data")
        assert json.loads(dlq_data)["data"] == "failed"
    finally:
        await redis_client.flushall()
        await redis_client.aclose()


async def test_publishing_and_consuming_a_single_message(
    publisher: Publisher, consumer: Consumer
) -> None:
    """Test basic publish and consume functionality."""
    captured_messages: list[Message] = []

    async def handler(message: Message):
        captured_messages.append(message)
        raise StopConsumer(ack=True)

    consumer_task = asyncio.create_task(consumer.run(handler))

    try:
        async with publisher as p:
            await p.publish_data(b"hello, world", {"howdy": "partner"})
    finally:
        await consumer_task

    assert len(captured_messages) == 1
    message = captured_messages[0]
    assert message.data == "hello, world"
    assert message.attributes == {"howdy": "partner"}

    remaining_message = await drain_one(consumer)
    assert not remaining_message


async def test_stopping_consumer_without_acking(
    publisher: Publisher, consumer: Consumer
) -> None:
    """Test that messages remain in queue when not acknowledged."""
    captured_messages: list[Message] = []

    async def handler(message: Message):
        captured_messages.append(message)
        raise StopConsumer(ack=False)

    consumer_task = asyncio.create_task(consumer.run(handler))

    try:
        async with publisher as p:
            await p.publish_data(b"hello, world", {"howdy": "partner"})
    finally:
        await consumer_task

    assert len(captured_messages) == 1
    message = captured_messages[0]
    assert message.data == "hello, world"
    assert message.attributes == {"howdy": "partner"}

    # Create a test consumer with short min_idle_time for faster testing
    test_consumer = create_consumer(
        "message-tests", min_idle_time=timedelta(seconds=0.1)
    )

    # Wait for the message to become "idle" (longer than min_idle_time)
    await asyncio.sleep(0.2)

    # Message should still be available since we didn't ack
    remaining_message = await drain_one(test_consumer)
    assert remaining_message is not None, "Message should be available for reclaiming"
    assert remaining_message == message


async def test_erroring_handler_does_not_ack(
    publisher: Publisher, consumer: Consumer
) -> None:
    """Test that failed message processing doesn't acknowledge the message."""
    captured_messages: list[Message] = []

    async def handler(message: Message):
        captured_messages.append(message)
        if len(captured_messages) == 1:
            raise ValueError("oops")
        else:
            raise StopConsumer(ack=True)

    consumer_task = asyncio.create_task(consumer.run(handler))

    try:
        async with publisher as p:
            await p.publish_data(b"hello, world", {"howdy": "partner"})
    finally:
        await consumer_task

    assert len(captured_messages) == 2
    message1, message2 = captured_messages
    assert message1 == message2  # Same message redelivered

    remaining_message = await drain_one(consumer)
    assert not remaining_message  # Finally acknowledged


async def test_publisher_will_avoid_sending_duplicate_messages_in_same_batch(
    deduplicating_publisher: Publisher, consumer: Consumer
):
    """Test deduplication within the same batch of messages."""
    captured_messages: list[Message] = []

    async def handler(message: Message):
        captured_messages.append(message)
        raise StopConsumer(ack=True)

    consumer_task = asyncio.create_task(consumer.run(handler))

    try:
        async with deduplicating_publisher as p:
            await p.publish_data(
                b"hello, world", {"my-message-id": "A", "howdy": "partner"}
            )
            await p.publish_data(
                b"hello, world", {"my-message-id": "A", "doesn't": "matter"}
            )
    finally:
        await consumer_task

    assert len(captured_messages) == 1
    message = captured_messages[0]
    assert message.data == "hello, world"
    assert message.attributes == {"my-message-id": "A", "howdy": "partner"}

    remaining_message = await drain_one(consumer)
    assert not remaining_message


async def test_publisher_keeps_messages_published_while_a_flush_awaits_deduplication(
    redis: Redis, cache: Cache, monkeypatch: pytest.MonkeyPatch
):
    """Regression test for https://github.com/PrefectHQ/prefect/issues/23791"""
    original_without_duplicates = cache.without_duplicates
    flush_in_flight = asyncio.Event()
    release_flush = asyncio.Event()

    async def without_duplicates_then_pause(
        attribute: str, messages: list[RedisStreamsMessage]
    ) -> list[RedisStreamsMessage]:
        # Pause after the dedup check has read the batch, while the flush is
        # still awaiting Redis
        result = await original_without_duplicates(attribute, messages)
        flush_in_flight.set()
        await release_flush.wait()
        return result

    monkeypatch.setattr(cache, "without_duplicates", without_duplicates_then_pause)

    async with Publisher(
        "message-tests",
        cache=cache,
        deduplicate_by="id",
        batch_size=100,
        publish_every=timedelta(milliseconds=10),
    ) as p:
        await p.publish_data(b"first", {"id": "1"})
        await asyncio.wait_for(flush_in_flight.wait(), timeout=5)
        await p.publish_data(b"second", {"id": "2"})
        release_flush.set()

    entries = await redis.xrange(_stream_key("message-tests"))
    assert [fields["data"] for _, fields in entries] == ["first", "second"]


async def test_publisher_retains_batch_when_deduplication_fails(
    redis: Redis, cache: Cache, monkeypatch: pytest.MonkeyPatch
):
    original_without_duplicates = cache.without_duplicates
    calls = 0

    async def fail_once(
        attribute: str, messages: list[RedisStreamsMessage]
    ) -> list[RedisStreamsMessage]:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise RedisConnectionError("boom")
        return await original_without_duplicates(attribute, messages)

    monkeypatch.setattr(cache, "without_duplicates", fail_once)

    async with Publisher(
        "message-tests", cache=cache, deduplicate_by="id", batch_size=1
    ) as p:
        with pytest.raises(RedisConnectionError):
            await p.publish_data(b"first", {"id": "1"})
        await p.publish_data(b"second", {"id": "2"})

    entries = await redis.xrange(_stream_key("message-tests"))
    assert [fields["data"] for _, fields in entries] == ["first", "second"]


async def test_repeatedly_failed_message_is_moved_to_dead_letter_queue(
    redis: Redis,
    deduplicating_publisher: Publisher,
    consumer: Consumer,
):
    """Test that messages are moved to DLQ after repeated failures."""
    captured_messages: list[Message] = []

    async def handler(message: Message):
        captured_messages.append(message)
        raise ValueError("Simulated failure")

    consumer_task = asyncio.create_task(consumer.run(handler))

    try:
        async with deduplicating_publisher as p:
            await p.publish_data(
                b"hello, world", {"howdy": "partner", "my-message-id": "A"}
            )

        # Wait for message to appear in DLQ
        while True:
            dlq_size = await redis.scard(consumer.subscription.dlq_key)
            if dlq_size > 0:
                break
            await asyncio.sleep(0.1)

    finally:
        if not consumer_task.done():
            consumer_task.cancel()
            try:
                await consumer_task
            except (asyncio.CancelledError, Exception):
                pass

    # Message should have been moved to DLQ after multiple retries
    assert len(captured_messages) == 4  # Original attempt + 3 retries
    for message in captured_messages:
        assert message.data == "hello, world"
        assert message.attributes == {"howdy": "partner", "my-message-id": "A"}

    # Verify message is in Redis DLQ
    dlq_messages = await redis.smembers(consumer.subscription.dlq_key)
    assert len(dlq_messages) == 1

    dlq_message_id = dlq_messages.pop()
    dlq_data = await redis.hget(dlq_message_id, "data")
    dlq_message_data = json.loads(dlq_data)

    assert dlq_message_data["data"] == "hello, world"
    assert dlq_message_data["attributes"] == {"howdy": "partner", "my-message-id": "A"}
    assert dlq_message_data["retry_count"] > 3

    remaining_message = await drain_one(consumer)
    assert not remaining_message


async def test_ephemeral_subscription(broker: str, publisher: Publisher):
    """Test ephemeral subscription lifecycle."""
    captured_messages: list[Message] = []

    async def handler(message: Message):
        captured_messages.append(message)
        raise StopConsumer(ack=True)

    async with ephemeral_subscription("message-tests") as consumer_kwargs:
        consumer = create_consumer(**consumer_kwargs)
        consumer_task = asyncio.create_task(consumer.run(handler))

        try:
            async with publisher as p:
                await p.publish_data(b"hello, world", {"howdy": "partner"})
        finally:
            await consumer_task

        assert len(captured_messages) == 1
        message = captured_messages[0]
        assert message.data == "hello, world"
        assert message.attributes == {"howdy": "partner"}

        remaining_message = await drain_one(consumer)
        assert not remaining_message


async def test_verify_ephemeral_cleanup(redis: Redis, broker: str):
    """Verify that ephemeral subscriptions do not create consumer groups."""
    async with ephemeral_subscription("message-tests") as consumer_kwargs:
        assert consumer_kwargs["use_consumer_group"] is False
        assert "group" not in consumer_kwargs

        async with create_publisher("message-tests") as p:
            await p.publish_data(b"hello, world", {"howdy": "partner"})

        groups = await redis.xinfo_groups("message-tests")
        assert groups == []

    groups = await redis.xinfo_groups("message-tests")
    assert groups == []


async def test_ephemeral_subscription_does_not_replay_old_messages(
    broker: str, publisher: Publisher
):
    """Ephemeral subscriptions should receive live messages, not stream history."""
    captured_messages: list[Message] = []

    async with publisher as p:
        await p.publish_data(b"old", {"message": "old"})

    async def handler(message: Message):
        captured_messages.append(message)
        raise StopConsumer(ack=True)

    async with ephemeral_subscription("message-tests") as consumer_kwargs:
        consumer = create_consumer(**consumer_kwargs)
        consumer_task = asyncio.create_task(consumer.run(handler))

        try:
            async with publisher as p:
                await p.publish_data(b"new", {"message": "new"})
        finally:
            await consumer_task

    assert len(captured_messages) == 1
    assert captured_messages[0].data == "new"
    assert captured_messages[0].attributes == {"message": "new"}


async def test_ephemeral_subscription_does_not_skip_messages_received_during_handler(
    broker: str,
):
    """Ephemeral XREAD consumers should advance from the last seen ID after startup."""
    captured_messages: list[Message] = []
    second_message_published = asyncio.Event()

    async def handler(message: Message):
        captured_messages.append(message)

        if len(captured_messages) == 1:
            async with create_publisher("message-tests") as p:
                await p.publish_data(b"second", {"message": "second"})
            second_message_published.set()
            await asyncio.sleep(0.1)
            return

        raise StopConsumer(ack=True)

    async with ephemeral_subscription("message-tests") as consumer_kwargs:
        consumer = create_consumer(**consumer_kwargs)
        consumer_task = asyncio.create_task(consumer.run(handler))

        try:
            async with create_publisher("message-tests") as p:
                await p.publish_data(b"first", {"message": "first"})
            await second_message_published.wait()
        finally:
            await consumer_task

    assert [message.data for message in captured_messages] == ["first", "second"]


async def test_ephemeral_subscription_trims_stream_without_consumer_groups(
    redis: Redis, broker: str, publisher: Publisher
):
    """Ephemeral XREAD consumers should still periodically trim their stream."""
    captured_messages: list[Message] = []

    async with publisher as p:
        for i in range(5):
            await p.publish_data(b"old", {"message": f"old-{i}"})

    assert await redis.xlen("message-tests") == 5

    async def handler(message: Message):
        captured_messages.append(message)
        if len(captured_messages) == 2:
            raise StopConsumer(ack=True)

    async with ephemeral_subscription("message-tests") as consumer_kwargs:
        consumer = create_consumer(**consumer_kwargs, trim_every=timedelta(seconds=0))
        consumer_task = asyncio.create_task(consumer.run(handler))

        try:
            async with publisher as p:
                await p.publish_data(b"new", {"message": "new-1"})
                await p.publish_data(b"new", {"message": "new-2"})
        finally:
            await consumer_task

    assert [message.attributes["message"] for message in captured_messages] == [
        "new-1",
        "new-2",
    ]
    assert await redis.xinfo_groups("message-tests") == []
    assert await redis.xlen("message-tests") < 7


@pytest.mark.parametrize("preexisting_entry", [False, True])
async def test_trimming_preserves_unread_entries_for_ephemeral_subscriber(
    redis: Redis, broker: str, preexisting_entry: bool
):
    """Trimming by a durable consumer group must not delete entries an active
    ephemeral subscriber has not read yet, and exiting the subscription must
    release the trim floor."""
    stream_name = "ephemeral-trim-protection"
    if preexisting_entry:
        await redis.xadd(stream_name, {"n": "0"})

    async with ephemeral_subscription(stream_name) as subscription:
        await redis.xadd(stream_name, {"n": "1"})
        await redis.xadd(stream_name, {"n": "2"})

        await redis.xgroup_create(stream_name, "group", id="0")
        await redis.xreadgroup("group", "c", {stream_name: ">"}, noack=True)
        await _trim_stream_to_lowest_delivered_id(stream_name)

        entries = await redis.xread({stream_name: subscription["starting_message_id"]})
        assert [fields["n"] for _, messages in entries for _, fields in messages] == [
            "1",
            "2",
        ]

    # Exiting the subscription unregisters the reader so trimming can advance.
    assert await redis.hgetall(_ephemeral_readers_key(stream_name)) == {}
    await _trim_stream_to_lowest_delivered_id(stream_name)
    remaining = [fields["n"] for _, fields in await redis.xrange(stream_name)]
    assert remaining == ["2"]


@pytest.mark.parametrize("pause_before", ["xinfo_groups", "xpending"])
async def test_subscription_opened_during_trim_keeps_new_messages(
    redis: Redis, monkeypatch: pytest.MonkeyPatch, pause_before: str
):
    stream = "subscribe-during-trim"
    old_id = await redis.xadd(stream, {"n": "old"})
    await redis.xgroup_create(stream, "durable", id="0")
    await redis.xreadgroup("durable", "c", {stream: ">"})

    # Either the group's delivery position or its oldest pending ID can
    # advance while the trim is in flight.
    paused = asyncio.Event()
    resume = asyncio.Event()
    read_position = getattr(redis, pause_before)

    async def wait_for_group_progress(*args, **kwargs):
        paused.set()
        await resume.wait()
        return await read_position(*args, **kwargs)

    monkeypatch.setattr(redis, pause_before, wait_for_group_progress)
    async with asyncio.TaskGroup() as tasks:
        trim = tasks.create_task(_trim_stream_to_lowest_delivered_id(stream))
        await asyncio.wait_for(paused.wait(), timeout=5)
        async with redis_ephemeral_subscription(stream) as subscription:
            first_id = await redis.xadd(stream, {"n": "1"})
            await redis.xadd(stream, {"n": "2"})
            await redis.xreadgroup("durable", "c", {stream: ">"})
            await redis.xack(stream, "durable", old_id, first_id)
            resume.set()
            await trim
            entries = await redis.xread({stream: subscription["starting_message_id"]})

    assert [fields["n"] for _, batch in entries for _, fields in batch] == ["1", "2"]


async def test_concurrent_ephemeral_subscriptions_with_same_group_do_not_collide(
    redis: Redis,
):
    """Two concurrent ephemeral subscriptions passing the same group name must
    use distinct registry fields so exiting one does not unregister the other."""
    stream_name = "ephemeral-shared-group"
    await redis.xadd(stream_name, {"n": "0"})

    async with redis_ephemeral_subscription(stream_name, group="shared") as sub_a:
        async with redis_ephemeral_subscription(stream_name, group="shared") as sub_b:
            assert sub_a["ephemeral_reader_id"] != sub_b["ephemeral_reader_id"]
            assert len(await redis.hgetall(_ephemeral_readers_key(stream_name))) == 2

        # sub_b exited, but sub_a must still be registered and protected from trim.
        assert len(await redis.hgetall(_ephemeral_readers_key(stream_name))) == 1
        await redis.xadd(stream_name, {"n": "1"})
        await redis.xadd(stream_name, {"n": "2"})
        await redis.xgroup_create(stream_name, "durable", id="0")
        await redis.xreadgroup("durable", "c", {stream_name: ">"}, noack=True)
        await _trim_stream_to_lowest_delivered_id(stream_name)

        entries = await redis.xread({stream_name: sub_a["starting_message_id"]})
        assert [fields["n"] for _, messages in entries for _, fields in messages] == [
            "1",
            "2",
        ]

    assert await redis.hgetall(_ephemeral_readers_key(stream_name)) == {}


@pytest.mark.parametrize("starting_message_id", [None, "1000", "1000-0"])
async def test_standalone_non_group_consumer_registers_before_xread_and_unregisters_on_stop(
    redis: Redis, monkeypatch: pytest.MonkeyPatch, starting_message_id: str | None
):
    """A Consumer constructed directly with use_consumer_group=False must
    register its initial floor before its first XREAD and remove its registry
    entry when run() exits."""
    consumer = Consumer(
        "message-tests",
        name="standalone-reader",
        use_consumer_group=False,
        starting_message_id=starting_message_id,
        block=timedelta(milliseconds=50),
    )
    stream = consumer.stream
    await redis.xgroup_create(stream, "durable", id="0", mkstream=True)
    original_xread = redis.xread

    async def trim_before_read(*args, **kwargs):
        for i in (1, 2):
            await redis.xadd(
                stream, {"data": str(i), "attributes": "{}"}, id=f"1000-{i}"
            )
        await redis.xreadgroup("durable", "c", {stream: ">"}, noack=True)
        await _trim_stream_to_lowest_delivered_id(stream)
        return await original_xread(*args, **kwargs)

    monkeypatch.setattr(redis, "xread", trim_before_read)
    message = await drain_one(consumer)
    assert message is not None and message.data == "1"
    assert await redis.hgetall(_ephemeral_readers_key(stream)) == {}


async def test_busy_ephemeral_reader_refreshes_before_idle_threshold(
    redis: Redis, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.setenv("PREFECT_REDIS_MESSAGING_CONSUMER_TRIM_IDLE_THRESHOLD", "1")
    stream = "busy-reader"
    seen = []
    async with redis_ephemeral_subscription(stream) as subscription:
        consumer = Consumer(**subscription, block=timedelta(seconds=10))
        for i in range(1, 6):
            await redis.xadd(
                stream, {"data": str(i), "attributes": "{}"}, id=f"1000-{i}"
            )
        await redis.xgroup_create(stream, "durable", id="0")
        await redis.xreadgroup("durable", "c", {stream: ">"}, noack=True)

        async def handler(message: Message):
            seen.append(message.data)
            if message.data == "2":
                # Advance the reader clock and age the first heartbeat in Redis.
                # A refresh after this batch must replace the expired timestamp.
                clock.monotonic.return_value += 0.75
                await redis.hset(
                    _ephemeral_readers_key(stream),
                    subscription["ephemeral_reader_id"],
                    "1000-1 0",
                )
            elif message.data == "3":
                await _trim_stream_to_lowest_delivered_id(stream)
            elif message.data == "5":
                raise StopConsumer(ack=True)

        with patch("prefect_redis.messaging.time") as clock:
            clock.monotonic.return_value = 0.0
            await consumer.run(handler)

    assert seen == ["1", "2", "3", "4", "5"]


async def test_atomic_ephemeral_reader_inspection_evicts_stale_and_preserves_active(
    redis: Redis, monkeypatch: pytest.MonkeyPatch
):
    """Trimming atomically evicts stale and malformed ephemeral reader entries
    while keeping fresh entries and protecting their unread stream entries."""
    monkeypatch.setenv("PREFECT_REDIS_MESSAGING_CONSUMER_TRIM_IDLE_THRESHOLD", "10")
    stream_name = "ephemeral-atomic-eviction"
    id1 = await redis.xadd(stream_name, {"n": "1"})
    id2 = await redis.xadd(stream_name, {"n": "2"})
    await redis.xadd(stream_name, {"n": "3"})

    await redis.xgroup_create(stream_name, "durable", id="0")
    await redis.xreadgroup("durable", "c", {stream_name: ">"}, noack=True)

    seconds, microseconds = await redis.time()
    now_ms = int(seconds) * 1000 + int(microseconds) // 1000
    readers_key = _ephemeral_readers_key(stream_name)
    await redis.hset(
        readers_key,
        mapping={
            "stale-reader": f"{id1} {now_ms - 60_000}",
            "malformed-reader": "not-a-valid-entry",
            "active-reader": f"{id2} {now_ms}",
        },
    )

    await _trim_stream_to_lowest_delivered_id(stream_name)

    remaining_readers = await redis.hgetall(readers_key)
    assert list(remaining_readers.keys()) == ["active-reader"]
    remaining_entries = [fields["n"] for _, fields in await redis.xrange(stream_name)]
    assert remaining_entries == ["2", "3"]

    # Stale entries are also evicted when the stream itself does not exist yet.
    absent_stream = "ephemeral-absent-stream"
    absent_readers_key = _ephemeral_readers_key(absent_stream)
    await redis.hset(absent_readers_key, "stale-reader", f"0-0 {now_ms - 60_000}")
    await _trim_stream_to_lowest_delivered_id(absent_stream)
    assert await redis.hgetall(absent_readers_key) == {}


async def test_trimming_preserves_unread_entries_for_slower_ephemeral_consumer(
    redis: Redis, broker: str, publisher: Publisher
):
    """A fast ephemeral consumer trimming the stream must not delete entries
    that a slower ephemeral consumer has not read yet."""
    fast_messages: list[str] = []
    slow_messages: list[str] = []
    slow_started = asyncio.Event()
    fast_done = asyncio.Event()
    total_messages = 5

    async def fast_handler(message: Message):
        fast_messages.append(message.attributes["n"])
        if len(fast_messages) == total_messages:
            fast_done.set()
            raise StopConsumer(ack=True)

    async def slow_handler(message: Message):
        slow_messages.append(message.attributes["n"])
        if len(slow_messages) == 1:
            slow_started.set()
            await fast_done.wait()
        if len(slow_messages) == total_messages:
            raise StopConsumer(ack=True)

    async with (
        ephemeral_subscription("message-tests") as fast_kwargs,
        ephemeral_subscription("message-tests") as slow_kwargs,
    ):
        fast_consumer = create_consumer(
            **fast_kwargs,
            trim_every=timedelta(seconds=0),
            block=timedelta(milliseconds=50),
        )
        slow_consumer = create_consumer(
            **slow_kwargs,
            trim_every=timedelta(seconds=0),
            block=timedelta(milliseconds=50),
        )
        fast_task = asyncio.create_task(fast_consumer.run(fast_handler))
        slow_task = asyncio.create_task(slow_consumer.run(slow_handler))

        try:
            async with publisher as p:
                for i in range(total_messages):
                    await p.publish_data(f"msg-{i}".encode(), {"n": str(i)})
            await asyncio.wait_for(slow_started.wait(), timeout=5.0)
            await asyncio.wait_for(fast_task, timeout=5.0)
            await asyncio.wait_for(slow_task, timeout=5.0)
        finally:
            for task in (fast_task, slow_task):
                if not task.done():
                    task.cancel()
                    try:
                        await task
                    except asyncio.CancelledError:
                        pass

    expected = [str(i) for i in range(total_messages)]
    assert fast_messages == expected
    assert slow_messages == expected


async def test_trimming_evicts_stale_ephemeral_reader(
    redis: Redis, monkeypatch: pytest.MonkeyPatch
):
    """An ephemeral reader whose heartbeat is older than trim_idle_threshold
    (e.g. from a hard-killed process) must not pin the stream; trimming removes
    it from the registry and logs a warning when unread entries may be trimmed."""
    stream_name = "test-trim-stale-ephemeral"
    for i in range(1, 4):
        await redis.xadd(stream_name, {"data": f"test{i}"}, id=f"1000-{i}")

    await redis.xgroup_create(stream_name, "active", id="0")
    messages = await redis.xreadgroup("active", "c1", {stream_name: ">"})
    await redis.xack(stream_name, "active", *[i for _, m in messages for i, _ in m])

    monkeypatch.setenv("PREFECT_REDIS_MESSAGING_CONSUMER_TRIM_IDLE_THRESHOLD", "1")
    seconds, microseconds = await redis.time()
    stale_ms = int(seconds) * 1000 + int(microseconds) // 1000 - 5000
    readers_key = _ephemeral_readers_key(stream_name)
    await redis.hset(readers_key, "ephemeral-dead-reader", f"1000-1 {stale_ms}")

    with patch("prefect_redis.messaging.logger.warning") as mock_warning:
        await _trim_stream_to_lowest_delivered_id(stream_name)

    mock_warning.assert_called_once()
    assert "ephemeral-dead-reader" in mock_warning.call_args.args
    assert await redis.hgetall(readers_key) == {}
    remaining = [message_id for message_id, _ in await redis.xrange(stream_name)]
    assert remaining == ["1000-3"]


async def test_trimming_does_not_warn_for_stale_ephemeral_reader_that_has_caught_up(
    redis: Redis, monkeypatch: pytest.MonkeyPatch
):
    stream_name = "test-trim-stale-ephemeral-caught-up"
    for i in range(1, 4):
        await redis.xadd(stream_name, {"data": f"test{i}"}, id=f"1000-{i}")

    await redis.xgroup_create(stream_name, "active", id="0")
    messages = await redis.xreadgroup("active", "c1", {stream_name: ">"}, count=2)
    await redis.xack(stream_name, "active", *[i for _, m in messages for i, _ in m])

    monkeypatch.setenv("PREFECT_REDIS_MESSAGING_CONSUMER_TRIM_IDLE_THRESHOLD", "1")
    seconds, microseconds = await redis.time()
    stale_ms = int(seconds) * 1000 + int(microseconds) // 1000 - 5000
    readers_key = _ephemeral_readers_key(stream_name)
    await redis.hset(readers_key, "ephemeral-caught-up", f"1000-3 {stale_ms}")

    with patch("prefect_redis.messaging.logger.warning") as mock_warning:
        await _trim_stream_to_lowest_delivered_id(stream_name)

    mock_warning.assert_not_called()
    assert await redis.hgetall(readers_key) == {}
    remaining = [message_id for message_id, _ in await redis.xrange(stream_name)]
    assert remaining == ["1000-2", "1000-3"]


@pytest.mark.parametrize("batch_size", [1, 5])
async def test_publisher_respects_batch_size(
    publisher: Publisher, consumer: Consumer, batch_size: int
):
    """Test that publisher respects the configured batch size."""
    messages = [(f"message-{i}".encode(), {"id": str(i)}) for i in range(10)]
    captured_messages: list[Message] = []

    async def handler(message: Message):
        captured_messages.append(message)
        if len(captured_messages) == len(messages):
            raise StopConsumer(ack=True)

    consumer_task = asyncio.create_task(consumer.run(handler))

    try:
        async with Publisher(
            "message-tests", cache=create_cache(), batch_size=batch_size
        ) as p:
            for data, attributes in messages:
                await p.publish_data(data, attributes)
    finally:
        await consumer_task

    assert len(captured_messages) == len(messages)
    for i, message in enumerate(captured_messages):
        assert message.data == f"message-{i}"
        assert message.attributes == {"id": str(i)}


async def test_trimming_streams(
    redis: Redis, publisher: Publisher, consumer_a: Consumer, consumer_b: Consumer
) -> None:
    """Test that streams are trimmed after messages are processed."""
    # Given the consumers an aggressive trimming frequency for the tests
    consumer_a.trim_every = timedelta(seconds=0)
    consumer_b.trim_every = timedelta(seconds=0)

    # Make sure we're starting with a clean slate
    assert await redis.xlen("message-tests") == 0

    # Publish a known number of messages to the stream
    TO_SEND = 113
    async with publisher as p:
        for i in range(TO_SEND):
            await p.publish_data(b"hello, world!", {"sequence": f"{i + 1}"})

    assert await redis.xlen("message-tests") == TO_SEND

    # ...then run two consumers that will each see some of the messages, capturing the
    # ones they've seen along the way
    seen_messages = {
        "A": set(),
        "B": set(),
    }

    async def handler(consumer_name: str, message: Message):
        sequence = int(message.attributes["sequence"])
        seen_messages[consumer_name].add(sequence)
        total_seen = sum(len(seen) for seen in seen_messages.values())
        if total_seen == TO_SEND:
            raise StopConsumer(ack=True)

    consumer_tasks = [
        asyncio.create_task(consumer_a.run(partial(handler, "A"))),
        asyncio.create_task(consumer_b.run(partial(handler, "B"))),
    ]
    for task in asyncio.as_completed(consumer_tasks):
        await task
        for task in consumer_tasks:
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
        break

    # ...then confirm that they have each seen some of the messages
    assert seen_messages["A"] | seen_messages["B"]
    assert seen_messages["A"], "Each consumer should have seen some messages"
    assert seen_messages["B"], "Each consumer should have seen some messages"

    # ...confirm that the stream has been trimmed at least partially
    assert await redis.xlen("message-tests") < TO_SEND


async def test_can_be_used_as_event_publisher(broker: str, cache: Cache):
    """Test that a Redis publisher can be used with an events client."""
    async with ephemeral_subscription("events") as consumer_kwargs:
        consumer = create_consumer(**consumer_kwargs)

        captured_events: list[ReceivedEvent] = []

        async def handler(message: Message):
            event = ReceivedEvent.model_validate_json(message.data)
            captured_events.append(event)
            if len(captured_events) == 1:
                raise StopConsumer(ack=True)

        consumer_task = asyncio.create_task(consumer.run(handler))

        async with PrefectServerEventsClient() as client:
            assert isinstance(client._publisher, EventPublisher)
            assert isinstance(client._publisher._publisher, Publisher)
            emitted_event = await client.emit(
                Event(
                    id=uuid.uuid4(),
                    occurred=datetime.now(tz=timezone.utc),
                    event="testing",
                    resource=Resource({"prefect.resource.id": "testing"}),
                )
            )
        await consumer_task

    assert captured_events == [emitted_event]


class TestRedisMessagingSettings:
    """Test the Redis messaging settings."""

    def test_publisher_settings(self):
        """Test Redis publisher settings."""
        settings = RedisMessagingPublisherSettings()
        assert settings.batch_size == 5
        assert settings.publish_every == timedelta(seconds=10)
        assert settings.deduplicate_by is None

    def test_consumer_settings(self):
        """Test Redis consumer settings."""
        settings = RedisMessagingConsumerSettings()
        assert settings.block == timedelta(seconds=1)
        assert settings.min_idle_time == timedelta(seconds=5)
        assert settings.max_retries == 3
        assert settings.trim_every == timedelta(seconds=60)
        assert settings.should_process_pending_messages is True
        assert settings.starting_message_id == "0"
        assert settings.automatically_acknowledge is True

    def test_publisher_settings_can_be_overridden(
        self, monkeypatch: pytest.MonkeyPatch
    ):
        """Test that Redis publisher settings can be overridden."""
        monkeypatch.setenv("PREFECT_REDIS_MESSAGING_PUBLISHER_BATCH_SIZE", "10")
        settings = RedisMessagingPublisherSettings()
        assert settings.batch_size == 10

    async def test_publisher_settings_are_cached_until_clients_are_cleared(
        self, monkeypatch: pytest.MonkeyPatch
    ):
        """Test that a changed setting applies once `clear_cached_clients` runs."""
        cache = Cache()
        monkeypatch.setenv("PREFECT_REDIS_MESSAGING_PUBLISHER_BATCH_SIZE", "7")
        assert Publisher("message-tests", cache=cache).batch_size == 7

        monkeypatch.setenv("PREFECT_REDIS_MESSAGING_PUBLISHER_BATCH_SIZE", "11")
        assert Publisher("message-tests", cache=cache).batch_size == 7

        await clear_cached_clients()
        assert Publisher("message-tests", cache=cache).batch_size == 11

    def test_consumer_settings_can_be_overridden(self, monkeypatch: pytest.MonkeyPatch):
        """Test that Redis consumer settings can be overridden."""
        monkeypatch.setenv("PREFECT_REDIS_MESSAGING_CONSUMER_BLOCK", "10")
        settings = RedisMessagingConsumerSettings()
        assert settings.block == timedelta(seconds=10)


async def test_trimming_with_no_delivered_messages(redis: Redis):
    """Test that stream trimming handles the case where no messages have been delivered."""

    stream_name = "test-trim-stream"

    # Create a stream with some messages
    await redis.xadd(stream_name, {"data": "test1"})
    await redis.xadd(stream_name, {"data": "test2"})

    # Create consumer groups that haven't consumed anything (last-delivered-id = "0-0")
    await redis.xgroup_create(stream_name, "group1", id="0", mkstream=True)
    await redis.xgroup_create(stream_name, "group2", id="0", mkstream=True)

    # This should not raise a ValueError due to min() on empty sequence
    await _trim_stream_to_lowest_delivered_id(stream_name)

    # Stream should remain unchanged since no messages were delivered
    length = await redis.xlen(stream_name)
    assert length == 2


async def test_trimming_nonexistent_stream(redis: Redis):
    """Test that trimming a stream that has never been published to is a no-op."""
    await _trim_stream_to_lowest_delivered_id("test-trim-stream-that-does-not-exist")


async def test_ephemeral_subscription_on_empty_topic_does_not_error(broker: str):
    """Ephemeral consumers on a topic that has never been published to should not
    treat the missing stream as a connection error and reconnect in a loop."""
    captured_messages: list[Message] = []

    async def handler(message: Message):
        captured_messages.append(message)
        raise StopConsumer(ack=True)

    with patch("prefect_redis.messaging.logger.warning") as mock_warning:
        async with ephemeral_subscription("never-published-topic") as consumer_kwargs:
            consumer = create_consumer(
                **consumer_kwargs,
                block=timedelta(milliseconds=50),
                trim_every=timedelta(seconds=0),
            )
            consumer_task = asyncio.create_task(consumer.run(handler))

            try:
                # give the consumer a chance to attempt a few empty reads and trims
                await asyncio.sleep(0.5)
                async with create_publisher(
                    "never-published-topic", cache=create_cache()
                ) as p:
                    await p.publish_data(b"hello", {"message": "hello"})
            finally:
                await consumer_task

    assert [message.data for message in captured_messages] == ["hello"]
    mock_warning.assert_not_called()


async def test_trimming_skips_idle_consumer_groups(
    redis: Redis, monkeypatch: pytest.MonkeyPatch
):
    """Test that stream trimming skips consumer groups with all consumers idle beyond threshold."""

    stream_name = "test-trim-idle-stream"

    # Create a stream with 10 messages
    message_ids = []
    for i in range(10):
        msg_id = await redis.xadd(stream_name, {"data": f"test{i}"})
        message_ids.append(msg_id)

    # Create two consumer groups
    await redis.xgroup_create(stream_name, "active-group", id="0")
    await redis.xgroup_create(stream_name, "stuck-group", id="0")

    # Active group consumes all messages
    messages = await redis.xreadgroup(
        groupname="active-group",
        consumername="consumer-1",
        streams={stream_name: ">"},
        count=10,
    )
    for stream, msgs in messages:
        for msg_id, data in msgs:
            await redis.xack(stream_name, "active-group", msg_id)

    # Stuck group only consumes first 3 messages
    messages = await redis.xreadgroup(
        groupname="stuck-group",
        consumername="consumer-2",
        streams={stream_name: ">"},
        count=3,
    )
    stuck_last_id = None
    for stream, msgs in messages:
        for msg_id, data in msgs:
            await redis.xack(stream_name, "stuck-group", msg_id)
            stuck_last_id = msg_id

    # Wait to make consumers idle (need to wait longer than the threshold)
    await asyncio.sleep(1.5)

    # Set a very short idle threshold for testing (1 second)
    # The setting expects seconds as an integer
    monkeypatch.setenv("PREFECT_REDIS_MESSAGING_CONSUMER_TRIM_IDLE_THRESHOLD", "1")

    # Create a new active consumer to allow trimming
    # This simulates an active consumer that keeps processing
    await redis.xreadgroup(
        groupname="active-group",
        consumername="consumer-3",  # New consumer with fresh idle time
        streams={stream_name: ">"},
        count=1,
    )

    # Trim the stream - should skip the stuck group but use the active group
    with patch("prefect_redis.messaging.logger.warning") as mock_warning:
        await _trim_stream_to_lowest_delivered_id(stream_name)

    # ...and warn that the stuck group's unread entries may be trimmed
    mock_warning.assert_called_once()
    assert "stuck-group" in mock_warning.call_args.args

    # Check results
    stream_info = await redis.xinfo_stream(stream_name)
    first_entry_id = (
        stream_info["first-entry"][0] if stream_info["first-entry"] else None
    )

    # The stream should be trimmed past the stuck group's position
    assert first_entry_id is not None
    assert first_entry_id > stuck_last_id

    # Should have trimmed most messages (keeping only the last one or few)
    assert (
        stream_info["length"] <= 2
    )  # Redis might keep 1-2 messages due to trimming behavior


async def test_trimming_preserves_pending_entries(redis: Redis):
    """Entries that a group has read but not acknowledged must survive a trim so
    they can be retried, even after the group has read past them."""
    stream_name = "test-trim-pending-stream"
    for i in range(1, 5):
        await redis.xadd(stream_name, {"data": f"test{i}"}, id=f"1000-{i}")

    await redis.xgroup_create(stream_name, "lagging", id="0")
    await redis.xgroup_create(stream_name, "ahead", id="0")

    # The lagging group fails to handle the first entry, then reads on
    await redis.xreadgroup("lagging", "c1", {stream_name: ">"}, count=1)
    messages = await redis.xreadgroup("lagging", "c1", {stream_name: ">"})
    await redis.xack(stream_name, "lagging", *[i for _, m in messages for i, _ in m])

    messages = await redis.xreadgroup("ahead", "c2", {stream_name: ">"})
    await redis.xack(stream_name, "ahead", *[i for _, m in messages for i, _ in m])

    await _trim_stream_to_lowest_delivered_id(stream_name)

    remaining = [message_id for message_id, _ in await redis.xrange(stream_name)]
    assert remaining == ["1000-1", "1000-2", "1000-3", "1000-4"]

    _, claimed, deleted = await redis.xautoclaim(
        stream_name, "lagging", "c1", min_idle_time=0, start_id="0-0"
    )
    assert [message_id for message_id, _ in claimed] == ["1000-1"]
    assert deleted == []


async def test_trimming_compares_ids_numerically(redis: Redis):
    """Stream IDs must be compared as numbers, not strings ("1000-10" > "1000-2")."""
    stream_name = "test-trim-numeric-stream"
    for i in range(1, 11):
        await redis.xadd(stream_name, {"data": f"test{i}"}, id=f"1000-{i}")

    await redis.xgroup_create(stream_name, "lagging", id="0")
    await redis.xgroup_create(stream_name, "ahead", id="0")

    messages = await redis.xreadgroup("lagging", "c1", {stream_name: ">"}, count=2)
    await redis.xack(stream_name, "lagging", *[i for _, m in messages for i, _ in m])
    messages = await redis.xreadgroup("ahead", "c2", {stream_name: ">"})
    await redis.xack(stream_name, "ahead", *[i for _, m in messages for i, _ in m])

    await _trim_stream_to_lowest_delivered_id(stream_name)

    remaining = [message_id for message_id, _ in await redis.xrange(stream_name)]
    assert remaining == [f"1000-{i}" for i in range(2, 11)]


async def test_trimming_warns_when_skipping_group_with_unread_entries(redis: Redis):
    """A group that has not read anything yet is excluded from the trim floor; the
    trim should warn that its unread entries may be trimmed."""
    stream_name = "test-trim-unread-stream"
    for i in range(1, 4):
        await redis.xadd(stream_name, {"data": f"test{i}"}, id=f"1000-{i}")

    await redis.xgroup_create(stream_name, "unread", id="0")
    await redis.xgroup_create(stream_name, "ahead", id="0")
    messages = await redis.xreadgroup("ahead", "c2", {stream_name: ">"})
    await redis.xack(stream_name, "ahead", *[i for _, m in messages for i, _ in m])

    with patch("prefect_redis.messaging.logger.warning") as mock_warning:
        await _trim_stream_to_lowest_delivered_id(stream_name)

    mock_warning.assert_called_once()
    assert "unread" in mock_warning.call_args.args


async def test_trimming_does_not_warn_for_idle_group_that_has_caught_up(
    redis: Redis, monkeypatch: pytest.MonkeyPatch
):
    stream_name = "test-trim-caught-up-stream"
    for i in range(1, 4):
        await redis.xadd(stream_name, {"data": f"test{i}"}, id=f"1000-{i}")

    await redis.xgroup_create(stream_name, "idle", id="0")
    await redis.xgroup_create(stream_name, "active", id="0")
    messages = await redis.xreadgroup("idle", "c1", {stream_name: ">"})
    await redis.xack(stream_name, "idle", *[i for _, m in messages for i, _ in m])

    monkeypatch.setenv("PREFECT_REDIS_MESSAGING_CONSUMER_TRIM_IDLE_THRESHOLD", "1")
    await asyncio.sleep(1.5)

    messages = await redis.xreadgroup("active", "c2", {stream_name: ">"}, count=2)
    await redis.xack(stream_name, "active", *[i for _, m in messages for i, _ in m])

    with patch("prefect_redis.messaging.logger.warning") as mock_warning:
        await _trim_stream_to_lowest_delivered_id(stream_name)

    mock_warning.assert_not_called()
    remaining = [message_id for message_id, _ in await redis.xrange(stream_name)]
    assert remaining == ["1000-2", "1000-3"]


async def test_process_pending_messages_warns_about_deleted_pending_entries(
    redis: Redis,
):
    """When XAUTOCLAIM reports pending entries whose stream entry no longer
    exists, the consumer should log them instead of dropping them silently."""
    consumer = Consumer("deleted-pending-tests", min_idle_time=timedelta(seconds=0))
    for i in range(1, 3):
        await redis.xadd(
            consumer.stream,
            {"data": f"test{i}", "attributes": "{}"},
            id=f"1000-{i}",
        )
    await redis.xgroup_create(consumer.stream, consumer.group, id="0")
    await redis.xreadgroup(consumer.group, consumer.name, {consumer.stream: ">"})
    await redis.xtrim(consumer.stream, minid="1000-2", approximate=False)

    handled: list[Message] = []

    async def handler(message: Message):
        handled.append(message)

    with patch("prefect_redis.messaging.logger.warning") as mock_warning:
        await consumer.process_pending_messages(handler, redis, 10)

    assert [message.data for message in handled] == ["test2"]
    mock_warning.assert_called_once()
    assert "1000-1" in mock_warning.call_args.args
    assert consumer.stream in mock_warning.call_args.args
    assert consumer.group in mock_warning.call_args.args


async def test_cleanup_empty_consumer_groups(redis: Redis):
    """Test that empty consumer groups that have consumed messages are cleaned up."""

    stream_name = "test-cleanup-stream"

    # Create a stream with a message
    await redis.xadd(stream_name, {"data": "test"})

    # Create multiple consumer groups
    await redis.xgroup_create(stream_name, "ephemeral-active-group", id="0")
    await redis.xgroup_create(stream_name, "ephemeral-abandoned-group", id="0")

    # Add a consumer to the active group and consume a message
    await redis.xreadgroup(
        groupname="ephemeral-active-group",
        consumername="consumer-1",
        streams={stream_name: ">"},
        count=1,
    )

    # Add a consumer to the abandoned group, consume a message, then remove the consumer
    # This simulates a group that was used but is now abandoned
    await redis.xreadgroup(
        groupname="ephemeral-abandoned-group",
        consumername="temp-consumer",
        streams={stream_name: ">"},
        count=1,
    )
    # Remove the consumer from the abandoned group (simulating it leaving)
    await redis.xgroup_delconsumer(
        stream_name, "ephemeral-abandoned-group", "temp-consumer"
    )

    # Verify both groups exist
    groups_before = await redis.xinfo_groups(stream_name)
    assert len(groups_before) == 2
    group_names_before = {g["name"] for g in groups_before}
    assert group_names_before == {
        "ephemeral-active-group",
        "ephemeral-abandoned-group",
    }

    # Run cleanup
    await _cleanup_empty_consumer_groups(stream_name)

    # Verify only the active group remains (abandoned group was deleted)
    groups_after = await redis.xinfo_groups(stream_name)
    assert len(groups_after) == 1
    assert groups_after[0]["name"] == "ephemeral-active-group"


async def test_cleanup_preserves_newly_created_empty_groups(redis: Redis):
    """Test that newly created empty consumer groups are NOT deleted.

    This is a regression test for the issue where empty ephemeral groups were
    deleted before users had a chance to add consumers to them. Groups with
    last-delivered-id of "0-0" (haven't consumed any messages yet) should be
    preserved to allow time for consumers to be added.
    """

    stream_name = "test-preserve-new-groups-stream"

    # Create a stream with a message
    await redis.xadd(stream_name, {"data": "test"})

    # Create empty ephemeral groups (simulating deployment scenario where groups
    # are created but consumers haven't been added yet)
    await redis.xgroup_create(stream_name, "ephemeral-new-group-1", id="0")
    await redis.xgroup_create(stream_name, "ephemeral-new-group-2", id="0")

    # Also create a non-ephemeral group to verify it's not affected
    await redis.xgroup_create(stream_name, "permanent-group", id="0")

    # Verify all groups exist and have last-delivered-id of "0-0"
    groups_before = await redis.xinfo_groups(stream_name)
    assert len(groups_before) == 3
    for group in groups_before:
        assert group["last-delivered-id"] == "0-0"

    # Run cleanup
    await _cleanup_empty_consumer_groups(stream_name)

    # Verify ALL groups still exist - none should be deleted because they
    # haven't consumed any messages yet (last-delivered-id == "0-0")
    groups_after = await redis.xinfo_groups(stream_name)
    assert len(groups_after) == 3
    group_names_after = {g["name"] for g in groups_after}
    assert group_names_after == {
        "ephemeral-new-group-1",
        "ephemeral-new-group-2",
        "permanent-group",
    }


async def test_consumer_recovers_from_redis_connection_error(
    broker: str, publisher: Publisher
):
    """Test that consumer reconnects after Redis connection error (issue #19080)."""
    captured_messages: list[Message] = []
    connection_error_count = 0

    async def handler(message: Message):
        captured_messages.append(message)
        if len(captured_messages) >= 2:
            raise StopConsumer(ack=True)

    consumer = create_consumer("message-tests")

    # We'll simulate a connection error by patching xreadgroup to fail once
    original_xreadgroup = Redis.xreadgroup

    async def failing_xreadgroup(self, *args, **kwargs):
        nonlocal connection_error_count
        if connection_error_count == 0:
            connection_error_count += 1
            raise RedisConnectionError("Simulated connection error")
        return await original_xreadgroup(self, *args, **kwargs)

    with patch.object(Redis, "xreadgroup", failing_xreadgroup):
        consumer_task = asyncio.create_task(consumer.run(handler))

        # Give the consumer time to hit the error and reconnect
        await asyncio.sleep(0.5)

        # Publish messages - these should be received after reconnection
        async with publisher as p:
            await p.publish_data(b"message-1", {"id": "1"})
            await p.publish_data(b"message-2", {"id": "2"})

        # Wait for consumer to process messages
        with anyio.move_on_after(5.0):
            await consumer_task

    # Verify the connection error was raised and recovered from
    assert connection_error_count == 1, "Should have encountered one connection error"

    # Verify messages were received after recovery
    assert len(captured_messages) == 2, (
        "Should have received both messages after recovery"
    )
    assert captured_messages[0].data == "message-1"
    assert captured_messages[1].data == "message-2"


async def test_clear_cached_clients():
    """Test that clear_cached_clients clears the cache."""
    # Get a client to populate the cache
    from prefect_redis.client import get_async_redis_client

    get_async_redis_client()  # Populate cache
    assert len(_client_cache) > 0, "Cache should have at least one client"

    # Clear the cache
    await clear_cached_clients()

    assert len(_client_cache) == 0, "Cache should be empty after clearing"


async def test_consumer_handles_orphan_pending_entries(
    redis: Redis, broker: str, publisher: Publisher
):
    """Test that orphan pending entries (None messages from XAUTOCLAIM) are
    handled gracefully: acknowledged and skipped without crashing the consumer."""
    captured_messages: list[Message] = []

    async def handler(message: Message):
        captured_messages.append(message)
        raise StopConsumer(ack=True)

    consumer = create_consumer("message-tests", min_idle_time=timedelta(seconds=0))

    async with publisher as p:
        await p.publish_data(b"real-message", {"id": "1"})

    original_xautoclaim = Redis.xautoclaim

    call_count = 0

    async def xautoclaim_with_orphan(self, *args, **kwargs):
        nonlocal call_count
        call_count += 1
        if call_count == 1:
            return [
                b"0-0",
                [(b"9999999999999-0", None)],
                [],
            ]
        return await original_xautoclaim(self, *args, **kwargs)

    with patch.object(Redis, "xautoclaim", xautoclaim_with_orphan):
        consumer_task = asyncio.create_task(consumer.run(handler))

        with anyio.move_on_after(5.0):
            await consumer_task

    assert call_count >= 1, "xautoclaim should have been called"
    assert len(captured_messages) == 1, (
        "Should have received the real message after skipping orphan"
    )
    assert captured_messages[0].data == "real-message"


async def test_batch_ack_excludes_failed_messages(
    redis: Redis, broker: str, publisher: Publisher
):
    """Test that when multiple messages are read in a single batch, only
    successfully handled messages are acknowledged. Failed messages should
    remain pending for retry via xautoclaim."""
    captured_messages: list[Message] = []

    async def handler(message: Message):
        captured_messages.append(message)
        if message.data == "fail-me":
            raise ValueError("Simulated failure")
        if len(captured_messages) >= 3:
            raise StopConsumer(ack=True)

    consumer = create_consumer("message-tests", read_batch_size=10)

    async with publisher as p:
        await p.publish_data(b"good-1", {"id": "1"})
        await p.publish_data(b"fail-me", {"id": "2"})
        await p.publish_data(b"good-2", {"id": "3"})

    consumer_task = asyncio.create_task(consumer.run(handler))
    with anyio.move_on_after(5.0):
        await consumer_task

    assert any(m.data == "good-1" for m in captured_messages)
    assert any(m.data == "good-2" for m in captured_messages)
    assert any(m.data == "fail-me" for m in captured_messages)

    # The failed message should still be pending (reclaimable)
    test_consumer = create_consumer(
        "message-tests", min_idle_time=timedelta(seconds=0.1)
    )
    await asyncio.sleep(0.2)
    remaining = await drain_one(test_consumer)
    assert remaining is not None, "Failed message should be reclaimable"
    assert remaining.data == "fail-me"


async def test_orphan_entries_acked_when_auto_ack_disabled(
    redis: Redis, broker: str, publisher: Publisher
):
    """Orphan pending entries (stream entry deleted but PEL entry remains) must
    be acknowledged even when automatically_acknowledge=False. Otherwise they
    get reclaimed indefinitely."""
    captured_messages: list[Message] = []

    async def handler(message: Message):
        captured_messages.append(message)
        raise StopConsumer(ack=True)

    consumer = create_consumer(
        "message-tests",
        min_idle_time=timedelta(seconds=0),
        automatically_acknowledge=False,
    )

    async with publisher as p:
        await p.publish_data(b"real-message", {"id": "1"})

    original_xautoclaim = Redis.xautoclaim
    call_count = 0
    orphan_id = b"9999999999999-0"

    async def xautoclaim_with_orphan(self, *args, **kwargs):
        nonlocal call_count
        call_count += 1
        if call_count == 1:
            return [b"0-0", [(orphan_id, None)], []]
        return await original_xautoclaim(self, *args, **kwargs)

    acked_ids: list[bytes] = []
    original_xack = Redis.xack

    async def tracking_xack(self, stream, group, *ids):
        acked_ids.extend(ids)
        return await original_xack(self, stream, group, *ids)

    with (
        patch.object(Redis, "xautoclaim", xautoclaim_with_orphan),
        patch.object(Redis, "xack", tracking_xack),
    ):
        consumer_task = asyncio.create_task(consumer.run(handler))
        with anyio.move_on_after(5.0):
            await consumer_task

    assert orphan_id in acked_ids, (
        "Orphan entry should be acked even with automatically_acknowledge=False"
    )
