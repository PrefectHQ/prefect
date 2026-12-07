from __future__ import annotations

import asyncio
import functools
import json
import socket
import time
import uuid
from contextlib import asynccontextmanager
from datetime import timedelta
from functools import partial
from types import TracebackType
from typing import (
    Annotated,
    Any,
    AsyncGenerator,
    Awaitable,
    Callable,
    Optional,
    Type,
    TypeVar,
    Union,
    cast,
)

import orjson
from pydantic import BeforeValidator, Field
from redis.asyncio import Redis
from redis.exceptions import RedisError, ResponseError
from typing_extensions import Self

from prefect._internal.retries import exponential_backoff_with_jitter
from prefect.logging import get_logger
from prefect.server.utilities.messaging import Cache as _Cache
from prefect.server.utilities.messaging import Consumer as _Consumer
from prefect.server.utilities.messaging import (
    Message,
    MessageHandler,
    StopConsumer,
)
from prefect.server.utilities.messaging import Publisher as _Publisher
from prefect.settings.base import PrefectBaseSettings, build_settings_config
from prefect_redis.client import (
    clear_cached_clients,
    cluster_key_prefix,
    get_async_redis_client,
)

logger = get_logger(__name__)


M = TypeVar("M", bound=Message)


def _is_missing_stream_error(exc: ResponseError) -> bool:
    """Whether a Redis error indicates the stream key does not exist."""
    return "no such key" in str(exc).lower()


def _interpret_string_as_timedelta_seconds(value: timedelta | str) -> timedelta:
    """Interpret a string as a timedelta in seconds."""
    if isinstance(value, str):
        return timedelta(seconds=int(value))
    return value


TimeDelta = Annotated[
    Union[str, timedelta],
    BeforeValidator(_interpret_string_as_timedelta_seconds),
]


class RedisMessagingPublisherSettings(PrefectBaseSettings):
    """Settings for the Redis messaging publisher.

    No settings are required to be set by the user but any of the settings can be
    overridden by the user using environment variables.

    Example:
        ```
        PREFECT_REDIS_MESSAGING_PUBLISHER_BATCH_SIZE=10
        PREFECT_REDIS_MESSAGING_PUBLISHER_PUBLISH_EVERY=10
        PREFECT_REDIS_MESSAGING_PUBLISHER_DEDUPLICATE_BY=message_id
        ```
    """

    model_config = build_settings_config(
        (
            "redis",
            "messaging",
            "publisher",
        ),
    )
    batch_size: int = Field(default=5)
    publish_every: TimeDelta = Field(default=timedelta(seconds=10))
    deduplicate_by: Optional[str] = Field(default=None)


@functools.cache
def _get_publisher_settings() -> RedisMessagingPublisherSettings:
    """Return the publisher settings, resolved once per process.

    The server creates a publisher for every event it emits, and resolving
    settings reads the environment and configuration files each time.
    `clear_cached_clients` clears this cache, as it does the messaging URL.
    """
    return RedisMessagingPublisherSettings()


class RedisMessagingConsumerSettings(PrefectBaseSettings):
    """Settings for the Redis messaging consumer.

    No settings are required to be set by the user but any of the settings can be
    overridden by the user using environment variables.

    Example:
        ```
        PREFECT_REDIS_MESSAGING_CONSUMER_BLOCK=10
        PREFECT_REDIS_MESSAGING_CONSUMER_MIN_IDLE_TIME=10
        PREFECT_REDIS_MESSAGING_CONSUMER_MAX_RETRIES=3
        PREFECT_REDIS_MESSAGING_CONSUMER_TRIM_EVERY=60
        PREFECT_REDIS_MESSAGING_CONSUMER_TRIM_IDLE_THRESHOLD=300
        ```
    """

    model_config = build_settings_config(
        (
            "redis",
            "messaging",
            "consumer",
        ),
    )
    block: TimeDelta = Field(default=timedelta(seconds=1))
    min_idle_time: TimeDelta = Field(default=timedelta(seconds=5))
    max_retries: int = Field(default=3)
    trim_every: TimeDelta = Field(default=timedelta(seconds=60))
    trim_idle_threshold: TimeDelta = Field(default=timedelta(minutes=5))
    should_process_pending_messages: bool = Field(default=True)
    starting_message_id: str = Field(default="0")
    automatically_acknowledge: bool = Field(default=True)


MESSAGE_DEDUPLICATION_LOOKBACK = timedelta(minutes=5)


def _topic_key_prefix(topic: str) -> str:
    return cluster_key_prefix(f"message:{topic}")


def _stream_key(topic: str) -> str:
    prefix = _topic_key_prefix(topic)
    if prefix.startswith("{"):
        return f"{prefix}:stream"
    return topic


def _deduplication_key(topic: str, attribute_value: Any) -> str:
    prefix = _topic_key_prefix(topic)
    if prefix.startswith("{"):
        return f"{prefix}:dedupe:{attribute_value}"
    return f"message:{topic}:{attribute_value}"


def _dlq_key(topic: str) -> str:
    prefix = _topic_key_prefix(topic)
    if prefix.startswith("{"):
        return f"{prefix}:dlq"
    return "dlq"


def _dlq_message_key(topic: str) -> str:
    prefix = _topic_key_prefix(topic)
    if prefix.startswith("{"):
        return f"{prefix}:dlq:{uuid.uuid4().hex}"
    return f"dlq:{uuid.uuid4().hex}"


def _ephemeral_readers_key(stream_name: str) -> str:
    if stream_name.startswith("{"):
        return f"{stream_name}:ephemeral-readers"
    return f"prefect:ephemeral-readers:{stream_name}"


_RECORD_EPHEMERAL_READER_SCRIPT = """
local t = redis.call('TIME')
local now_ms = tonumber(t[1]) * 1000 + math.floor(tonumber(t[2]) / 1000)
redis.call('HSET', KEYS[1], ARGV[1], ARGV[2] .. ' ' .. tostring(now_ms))
return now_ms
"""

_INSPECT_AND_EVICT_EPHEMERAL_READERS_SCRIPT = """
local t = redis.call('TIME')
local now_ms = tonumber(t[1]) * 1000 + math.floor(tonumber(t[2]) / 1000)
local threshold_ms = tonumber(ARGV[1])
local entries = redis.call('HGETALL', KEYS[1])
local active = {}
local stale = {}
for i = 1, #entries, 2 do
    local reader = entries[i]
    local val = entries[i + 1]
    local last_id, hb_str = string.match(val, '^(%d+%-%d+)%s+(%d+)$')
    local hb_ms = tonumber(hb_str)
    if not last_id or not hb_ms then
        redis.call('HDEL', KEYS[1], reader)
        table.insert(stale, reader)
        table.insert(stale, '')
        table.insert(stale, 'malformed registry entry')
    else
        local idle_ms = now_ms - hb_ms
        if idle_ms > threshold_ms then
            redis.call('HDEL', KEYS[1], reader)
            table.insert(stale, reader)
            table.insert(stale, last_id)
            table.insert(
                stale,
                'idle ' .. tostring(idle_ms) .. 'ms > ' .. tostring(threshold_ms) .. 'ms'
            )
        else
            table.insert(active, last_id)
        end
    end
end
return {active, stale}
"""


async def _record_ephemeral_reader_position(
    redis_client: Redis, stream_name: str, reader_name: str, last_id: str
) -> None:
    # XREAD treats a missing sequence number as zero.
    normalized_id = f"{last_id}-0" if last_id.isdecimal() else last_id
    await redis_client.eval(
        _RECORD_EPHEMERAL_READER_SCRIPT,
        1,
        _ephemeral_readers_key(stream_name),
        reader_name,
        normalized_id,
    )


async def _remove_ephemeral_reader(
    redis_client: Redis, stream_name: str, reader_name: str
) -> None:
    await redis_client.hdel(_ephemeral_readers_key(stream_name), reader_name)


class Cache(_Cache):
    def __init__(self, topic: str = "messaging-cache"):
        self.topic = topic
        self._client: Redis = get_async_redis_client()

    async def clear_recently_seen_messages(self) -> None:
        return

    async def without_duplicates(self, attribute: str, messages: list[M]) -> list[M]:
        messages_with_attribute: list[M] = []
        messages_without_attribute: list[M] = []
        async with self._client.pipeline() as p:
            for m in messages:
                if m.attributes is None or attribute not in m.attributes:
                    logger.warning(
                        "Message is missing deduplication attribute %r",
                        attribute,
                        extra={"event_message": m},
                    )
                    messages_without_attribute.append(m)
                    continue
                p.set(
                    _deduplication_key(self.topic, m.attributes[attribute]),
                    "1",
                    nx=True,
                    ex=MESSAGE_DEDUPLICATION_LOOKBACK,
                )
                messages_with_attribute.append(m)
            results: list[Optional[bool]] = await p.execute()

        return [
            m for i, m in enumerate(messages_with_attribute) if results[i]
        ] + messages_without_attribute

    async def forget_duplicates(self, attribute: str, messages: list[M]) -> None:
        async with self._client.pipeline() as p:
            for m in messages:
                if m.attributes is None or attribute not in m.attributes:
                    logger.warning(
                        "Message is missing deduplication attribute %r",
                        attribute,
                        extra={"event_message": m},
                    )
                    continue
                p.delete(_deduplication_key(self.topic, m.attributes[attribute]))
            await p.execute()


class RedisStreamsMessage:
    """
    A message sent to a Redis stream.
    """

    def __init__(
        self,
        data: Union[bytes, str],
        attributes: dict[str, Any],
        acker: Union[Callable[[], Awaitable[None]], None] = None,
    ) -> None:
        self.data = data.decode() if isinstance(data, bytes) else data
        self.attributes = attributes
        self.acker = acker

    def __eq__(self, other: Any) -> bool:
        return self.data == other.data and self.attributes == other.attributes

    async def acknowledge(self) -> None:
        assert self.acker is not None
        await self.acker()


class Subscription:
    """
    A subscription-like object for Redis. We mimic the memory subscription interface
    so that we can set max_retries and handle dead letter queue storage in Redis.
    """

    def __init__(self, max_retries: int = 3, dlq_key: str = "dlq"):
        self.max_retries = max_retries
        self.dlq_key = dlq_key


class Publisher(_Publisher):
    def __init__(
        self,
        topic: str,
        cache: _Cache,
        deduplicate_by: Optional[str] = None,
        batch_size: Optional[int] = None,
        publish_every: Optional[timedelta] = None,
    ):
        settings = _get_publisher_settings()

        self.topic = topic
        self.stream = _stream_key(topic)
        self.cache = cache
        self.deduplicate_by = (
            deduplicate_by if deduplicate_by is not None else settings.deduplicate_by
        )
        self.batch_size = batch_size if batch_size is not None else settings.batch_size
        self.publish_every = (
            publish_every if publish_every is not None else settings.publish_every
        )
        self._periodic_task: Optional[asyncio.Task[None]] = None

    async def __aenter__(self) -> Self:
        self._client = get_async_redis_client()
        self._batch: list[RedisStreamsMessage] = []
        self._flush_lock = asyncio.Lock()

        if self.publish_every is not None:
            interval = self.publish_every.total_seconds()

            async def _publish_periodically() -> None:
                while True:
                    await asyncio.sleep(interval)
                    await asyncio.shield(self._publish_current_batch())

            self._periodic_task = asyncio.create_task(_publish_periodically())

        return self

    async def __aexit__(
        self,
        exc_type: Optional[Type[BaseException]],
        exc_val: Optional[BaseException],
        exc_tb: Optional[TracebackType],
    ) -> None:
        if not hasattr(self, "_batch"):
            raise RuntimeError("Use this publisher as an async context manager")

        try:
            if self._periodic_task:
                self._periodic_task.cancel()
            await self._publish_current_batch()
        except Exception:
            if self.deduplicate_by:
                await self.cache.forget_duplicates(self.deduplicate_by, self._batch)
            raise

    async def publish_data(self, data: bytes, attributes: dict[str, Any]):
        if not hasattr(self, "_batch"):
            raise RuntimeError("Use this publisher as an async context manager")

        self._batch.append(RedisStreamsMessage(data=data, attributes=attributes))
        if len(self._batch) >= self.batch_size:
            await asyncio.shield(self._publish_current_batch())

    async def _publish_current_batch(self) -> None:
        async with self._flush_lock:
            if not self._batch:
                return

            # Take ownership of the batch before awaiting so that messages
            # published while this flush is in flight land in a fresh batch.
            batch, self._batch = self._batch, []

            if self.deduplicate_by:
                try:
                    to_publish = await self.cache.without_duplicates(
                        self.deduplicate_by, batch
                    )
                except BaseException:
                    self._batch[:0] = batch
                    raise
            else:
                to_publish = batch

            try:
                for message in to_publish:
                    await self._client.xadd(
                        self.stream,
                        {
                            "data": message.data,
                            "attributes": orjson.dumps(message.attributes),
                        },
                    )
            except Exception:
                if self.deduplicate_by:
                    await self.cache.forget_duplicates(self.deduplicate_by, to_publish)
                raise


class Consumer(_Consumer):
    """
    Consumer implementation for Redis Streams with DLQ support.
    """

    def __init__(
        self,
        topic: str,
        name: Optional[str] = None,
        group: Optional[str] = None,
        block: Optional[timedelta] = None,
        min_idle_time: Optional[timedelta] = None,
        should_process_pending_messages: Optional[bool] = None,
        starting_message_id: Optional[str] = None,
        automatically_acknowledge: Optional[bool] = None,
        max_retries: Optional[int] = None,
        trim_every: Optional[timedelta] = None,
        read_batch_size: Optional[int] = 1,
        use_consumer_group: bool = True,
        ephemeral_reader_id: Optional[str] = None,
    ):
        settings = RedisMessagingConsumerSettings()

        self.topic = topic
        self.name = name or topic
        self.stream = _stream_key(topic)
        self.group = group or topic  # Use topic as default group name
        self.block = block if block is not None else settings.block
        if not use_consumer_group and settings.trim_idle_threshold > timedelta(0):
            # A read can start just before a heartbeat is due and then block
            # for another full interval. Leave time for both plus scheduling
            # delays. Redis treats BLOCK 0 as an indefinite wait.
            max_block = settings.trim_idle_threshold / 3
            self.block = min(self.block or max_block, max_block)
        self.min_idle_time = (
            min_idle_time if min_idle_time is not None else settings.min_idle_time
        )
        self.should_process_pending_messages = (
            should_process_pending_messages
            if should_process_pending_messages is not None
            else settings.should_process_pending_messages
        )
        self.starting_message_id = (
            starting_message_id
            if starting_message_id is not None
            else settings.starting_message_id
        )
        self.automatically_acknowledge = (
            automatically_acknowledge
            if automatically_acknowledge is not None
            else settings.automatically_acknowledge
        )
        self.trim_every = trim_every if trim_every is not None else settings.trim_every

        self.subscription = Subscription(
            max_retries=max_retries
            if max_retries is not None
            else settings.max_retries,
            dlq_key=_dlq_key(topic),
        )
        self._retry_counts: dict[str, int] = {}

        self._last_trimmed: Optional[float] = None
        self._last_ephemeral_heartbeat: Optional[float] = None
        self._read_batch_size: Optional[int] = read_batch_size
        self.use_consumer_group = use_consumer_group
        self._owns_ephemeral_registration = ephemeral_reader_id is None
        self._ephemeral_reader_id = (
            ephemeral_reader_id or f"{self.name}:{uuid.uuid4().hex}"
        )

    async def _ensure_stream_and_group(self, redis_client: Redis) -> None:
        """Ensure the stream and consumer group exist."""
        try:
            # Create consumer group and stream if they don't exist
            await redis_client.xgroup_create(
                self.stream, self.group, id=self.starting_message_id, mkstream=True
            )
        except ResponseError as e:
            if "BUSYGROUP Consumer Group name already exists" not in str(e):
                raise
            logger.debug("Consumer group already exists: %s", e)

    async def _heartbeat_ephemeral_reader(
        self, redis_client: Redis, last_id: str, *, force: bool = False
    ) -> None:
        now = time.monotonic()
        if (
            not force
            and self._last_ephemeral_heartbeat is not None
            and now - self._last_ephemeral_heartbeat < self.block.total_seconds()
        ):
            return
        try:
            await _record_ephemeral_reader_position(
                redis_client, self.stream, self._ephemeral_reader_id, last_id
            )
            self._last_ephemeral_heartbeat = now
        except Exception as exc:
            logger.debug(
                "Unable to update ephemeral reader position for %r on stream %s: %s",
                self._ephemeral_reader_id,
                self.stream,
                exc,
            )

    async def _run_without_consumer_group(
        self, handler: MessageHandler, redis_client: Redis
    ) -> None:
        last_id = self.starting_message_id

        if self._owns_ephemeral_registration:
            await self._heartbeat_ephemeral_reader(redis_client, last_id, force=True)

        while True:
            stream_entries = await redis_client.xread(
                streams={self.stream: last_id},
                count=self._read_batch_size,
                block=max(1, int(self.block.total_seconds() * 1000)),
            )

            if not stream_entries:
                await self._heartbeat_ephemeral_reader(redis_client, last_id)
                await self._trim_stream_if_necessary(last_id)
                continue

            for _, messages in stream_entries:
                for message_id, message in messages:
                    last_id = (
                        message_id.decode()
                        if isinstance(message_id, bytes)
                        else message_id
                    )
                    self.starting_message_id = last_id
                    try:
                        await self._handle_message(
                            message_id,
                            message,
                            handler,
                            _noop_ack,
                        )
                    except StopConsumer:
                        await self._heartbeat_ephemeral_reader(
                            redis_client, last_id, force=True
                        )
                        await self._trim_stream_if_necessary(last_id)
                        return
                    except Exception:
                        logger.exception(
                            "Error handling message %s in consumer %s, continuing",
                            message_id,
                            self.name,
                        )

            await self._heartbeat_ephemeral_reader(redis_client, last_id)
            await self._trim_stream_if_necessary(last_id)

    async def process_pending_messages(
        self,
        handler: MessageHandler,
        redis_client: Redis,
        message_batch_size: int,
        start_id: str = "0-0",
    ):
        acker = partial(redis_client.xack, self.stream, self.group)

        while True:
            result = await redis_client.xautoclaim(
                name=self.stream,
                groupname=self.group,
                consumername=self.name,
                min_idle_time=int(self.min_idle_time.total_seconds() * 1000),
                start_id=start_id,
                count=message_batch_size,
            )
            next_start_id, claimed_messages = result[0], result[1]

            # Since Redis 7.0, the third element lists pending entries that no
            # longer exist in the stream; Redis has already removed them from the
            # PEL, so they can't be retried or dead-lettered
            deleted_ids = result[2] if len(result) > 2 else []
            if deleted_ids:
                logger.warning(
                    "%d pending entries were deleted from stream %s before "
                    "consumer group %s processed them: %s",
                    len(deleted_ids),
                    self.stream,
                    self.group,
                    ", ".join(
                        i.decode() if isinstance(i, bytes) else i for i in deleted_ids
                    ),
                )

            if not claimed_messages:
                break

            ids_to_ack: list[bytes] = []

            for message_id, message in claimed_messages:
                if message is None:
                    msg_id_str = (
                        message_id.decode()
                        if isinstance(message_id, bytes)
                        else message_id
                    )
                    logger.warning(
                        "Skipping orphan pending entry %s "
                        "(stream entry missing, acknowledging to prevent re-claim)",
                        msg_id_str,
                    )
                    await acker(message_id)
                    continue
                try:
                    should_ack = await self._handle_message(
                        message_id, message, handler, acker
                    )
                    if should_ack:
                        ids_to_ack.append(message_id)
                except StopConsumer as e:
                    if e.ack:
                        ids_to_ack.append(message_id)
                    if self.automatically_acknowledge:
                        await self._batch_ack(redis_client, ids_to_ack)
                    raise

            if self.automatically_acknowledge:
                await self._batch_ack(redis_client, ids_to_ack)

            start_id = next_start_id

    async def run(self, handler: MessageHandler) -> None:
        attempt = 0
        base_delay = 1.0
        max_delay = 60.0

        try:
            while True:  # Outer loop for connection resilience
                try:
                    redis_client: Redis = get_async_redis_client()

                    if not self.use_consumer_group:
                        await self._run_without_consumer_group(handler, redis_client)
                        return

                    # Ensure stream and group exist before processing messages
                    await self._ensure_stream_and_group(redis_client)

                    # Reset attempt counter on successful connection
                    if attempt > 0:
                        logger.info(
                            f"Consumer {self.name} reconnected to Redis successfully"
                        )
                    attempt = 0

                    # Process messages
                    while True:
                        if self.should_process_pending_messages:
                            try:
                                await self.process_pending_messages(
                                    handler, redis_client, self._read_batch_size
                                )
                            except StopConsumer:
                                return
                            except Exception:
                                logger.exception(
                                    "Error processing pending messages in "
                                    "consumer %s, continuing",
                                    self.name,
                                )

                        # Read new messages
                        try:
                            stream_entries = await redis_client.xreadgroup(
                                groupname=self.group,
                                consumername=self.name,
                                streams={self.stream: ">"},
                                count=self._read_batch_size,
                                block=int(self.block.total_seconds() * 1000),
                            )
                        except ResponseError as e:
                            logger.error(f"Failed to read from stream: {e}")
                            raise

                        if not stream_entries:
                            await self._trim_stream_if_necessary()
                            continue

                        acker = partial(redis_client.xack, self.stream, self.group)
                        ids_to_ack: list[bytes] = []

                        for _, messages in stream_entries:
                            for message_id, message in messages:
                                try:
                                    should_ack = await self._handle_message(
                                        message_id, message, handler, acker
                                    )
                                    if should_ack:
                                        ids_to_ack.append(message_id)
                                except StopConsumer as e:
                                    if e.ack:
                                        ids_to_ack.append(message_id)
                                    if self.automatically_acknowledge:
                                        await self._batch_ack(redis_client, ids_to_ack)
                                    return
                                except Exception:
                                    logger.exception(
                                        "Error handling message %s in "
                                        "consumer %s, continuing",
                                        message_id,
                                        self.name,
                                    )

                        if self.automatically_acknowledge:
                            await self._batch_ack(redis_client, ids_to_ack)

                        await self._trim_stream_if_necessary()

                except RedisError as e:
                    # Connection lost or Redis error - log and retry with backoff
                    delay = exponential_backoff_with_jitter(
                        attempt, base_delay, max_delay
                    )
                    logger.warning(
                        f"Redis connection error in consumer {self.name}, "
                        f"reconnecting in {delay:.1f}s (attempt {attempt + 1}): {e}"
                    )

                    # Clear cached clients to force fresh connections
                    await clear_cached_clients()

                    await asyncio.sleep(delay)
                    attempt += 1
        finally:
            if not self.use_consumer_group and self._owns_ephemeral_registration:
                try:
                    await _remove_ephemeral_reader(
                        get_async_redis_client(),
                        self.stream,
                        self._ephemeral_reader_id,
                    )
                except Exception as exc:
                    logger.debug(
                        "Unable to remove ephemeral reader %r for stream %s: %s",
                        self._ephemeral_reader_id,
                        self.stream,
                        exc,
                    )

    async def _handle_message(
        self,
        message_id: bytes,
        message: dict[str, Any],
        handler: MessageHandler,
        acker: Callable[..., Awaitable[int]],
    ) -> bool:
        """Handle a single message. Returns True if the message should be
        acknowledged, False if it failed and should stay pending for retry."""
        redis_stream_message = RedisStreamsMessage(
            data=message["data"],
            attributes=orjson.loads(message["attributes"]),
            acker=cast(Callable[[], Awaitable[None]], partial(acker, message_id)),
        )
        msg_id_str = (
            message_id.decode() if isinstance(message_id, bytes) else message_id
        )

        try:
            await handler(redis_stream_message)
            return True
        except StopConsumer as e:
            if not e.ack:
                await self._on_message_failure(redis_stream_message, msg_id_str)
            raise
        except Exception:
            await self._on_message_failure(redis_stream_message, msg_id_str)
            return False

    async def _batch_ack(self, redis_client: Redis, ids_to_ack: list[bytes]) -> None:
        """Acknowledge message IDs in a single xack call."""
        if ids_to_ack:
            await redis_client.xack(self.stream, self.group, *ids_to_ack)

    async def _on_message_failure(self, msg: RedisStreamsMessage, msg_id_str: str):
        current_count = self._retry_counts.get(msg_id_str, 0) + 1
        self._retry_counts[msg_id_str] = current_count

        if current_count > self.subscription.max_retries:
            # Move to DLQ
            await self._send_to_dlq(msg, current_count)
            # Acknowledge so it's no longer pending
            await msg.acknowledge()
        else:
            # Leave it pending. xautoclaim will re-claim it next time.
            pass

    async def _send_to_dlq(self, msg: RedisStreamsMessage, retry_count: int):
        """Store failed messages in Redis instead of filesystem"""
        logger.exception(
            "Message could not be processed after %d retries; sending to dead letter queue",
            retry_count,
        )
        redis_client: Redis = get_async_redis_client()

        # Convert data to a string if bytes
        data_str = msg.data.decode() if isinstance(msg.data, bytes) else msg.data
        dlq_message = {
            "data": data_str,
            "attributes": msg.attributes,
            "retry_count": retry_count,
            "timestamp": str(asyncio.get_event_loop().time()),
            "message_id": str(uuid.uuid4().hex),
        }

        # Store in Redis as a hash
        message_id = _dlq_message_key(self.topic)
        await redis_client.hset(message_id, mapping={"data": json.dumps(dlq_message)})
        # Add to a Redis set for easy retrieval
        await redis_client.sadd(self.subscription.dlq_key, message_id)

    async def _trim_stream_if_necessary(
        self, latest_delivered_id: Optional[str] = None
    ) -> None:
        now = time.monotonic()
        if self._last_trimmed is None:
            self._last_trimmed = now

        if now - self._last_trimmed > self.trim_every.total_seconds():
            if not self.use_consumer_group and latest_delivered_id is not None:
                await self._heartbeat_ephemeral_reader(
                    get_async_redis_client(), latest_delivered_id, force=True
                )
            await _trim_stream_to_lowest_delivered_id(
                self.stream, latest_delivered_id=latest_delivered_id
            )
            await _cleanup_empty_consumer_groups(self.stream)
            self._last_trimmed = now


@asynccontextmanager
async def ephemeral_subscription(
    topic: str, source: Optional[str] = None, group: Optional[str] = None
) -> AsyncGenerator[dict[str, Any], None]:
    source = source or topic
    source_stream = _stream_key(source)
    name = group or f"ephemeral-{socket.gethostname()}-{uuid.uuid4().hex}"
    redis_client: Redis = get_async_redis_client()

    reader_id = f"{name}:{uuid.uuid4().hex}"
    await _record_ephemeral_reader_position(
        redis_client, source_stream, reader_id, "0-0"
    )

    # Ephemeral subscribers only need live messages from this point forward; they do
    # not need durable consumer-group state. Using XREAD avoids leaking Redis
    # consumer groups when a process is killed before context manager cleanup runs,
    # while recording a heartbeated reader position prevents stream trimming from
    # deleting unread entries. Registering "0-0" before snapshotting the stream
    # prevents a concurrent trim from deleting entries added during setup.
    try:
        try:
            stream_info = await redis_client.xinfo_stream(source_stream)
            starting_message_id = stream_info["last-generated-id"]
        except ResponseError as exc:
            if not _is_missing_stream_error(exc):
                raise
            starting_message_id = "0-0"

        if starting_message_id != "0-0":
            await _record_ephemeral_reader_position(
                redis_client, source_stream, reader_id, starting_message_id
            )

        yield {
            "topic": source,
            "name": name,
            "starting_message_id": starting_message_id,
            "use_consumer_group": False,
            "ephemeral_reader_id": reader_id,
        }
    finally:
        try:
            await _remove_ephemeral_reader(
                get_async_redis_client(), source_stream, reader_id
            )
        except Exception as exc:
            logger.debug(
                "Unable to remove ephemeral reader %r for stream %s: %s",
                reader_id,
                source_stream,
                exc,
            )


async def _noop_ack(*args: Any, **kwargs: Any) -> int:
    return 0


@asynccontextmanager
async def break_topic():
    from unittest import mock

    publishing_mock = mock.AsyncMock(side_effect=ValueError("oops"))

    with mock.patch(
        "redis.asyncio.client.Redis.xadd",
        publishing_mock,
    ):
        yield


def _parse_stream_id(stream_id: str | bytes) -> tuple[int, int]:
    """Parse a Redis stream ID into a `(milliseconds, sequence)` tuple so IDs
    compare numerically rather than as strings."""
    if isinstance(stream_id, bytes):
        stream_id = stream_id.decode()
    ms, _, seq = stream_id.partition("-")
    return int(ms), int(seq or 0)


def _warn_if_skipped_group_has_unprocessed_entries(
    stream_name: str, group: dict[str, Any], reason: str
) -> None:
    pending = group.get("pending") or 0
    # `lag` is missing before Redis 7.0 and can be null when Redis can't compute it
    lag = group.get("lag")
    if pending or lag:
        logger.warning(
            "Excluding consumer group %r (%s) from the trim floor of stream %s "
            "while it has %d pending entries and a lag of %s; entries it has not "
            "processed may be trimmed",
            group["name"],
            reason,
            stream_name,
            pending,
            "unknown" if lag is None else lag,
        )


async def _trim_stream_to_lowest_delivered_id(
    stream_name: str, latest_delivered_id: Optional[str] = None
) -> None:
    """
    Trims a Redis stream by removing messages that have been processed by all
    active consumers.

    Each consumer group's floor is its oldest pending (delivered but not yet
    acknowledged) entry if it has one, otherwise its last-delivered-id. Active
    ephemeral subscribers also record their last-read ID with a heartbeat in a
    per-stream registry hash so trimming does not delete entries they have not
    read yet. This function finds the lowest floor across all active consumer
    groups, active registered ephemeral readers, and any calling
    non-consumer-group reader, then trims the stream up to that point.

    Consumer groups with all consumers idle beyond the configured threshold,
    groups that have not read anything yet, and ephemeral readers whose
    heartbeat is older than the idle threshold are excluded from the trimming
    calculation to prevent inactive consumers from blocking stream trimming.

    Args:
        stream_name: The name of the Redis stream to trim
        latest_delivered_id: The latest ID delivered to a non-consumer-group reader.
    """
    redis_client: Redis = get_async_redis_client()
    settings = RedisMessagingConsumerSettings()
    idle_threshold_ms = int(settings.trim_idle_threshold.total_seconds() * 1000)

    floor_ids: list[str] = []
    if latest_delivered_id and _parse_stream_id(latest_delivered_id) != (0, 0):
        floor_ids.append(latest_delivered_id)

    # Get information about all consumer groups for this stream
    try:
        groups = await redis_client.xinfo_groups(stream_name)
    except ResponseError as exc:
        if not _is_missing_stream_error(exc):
            raise
        # Still evict stale registrations for a topic that has never been published.
        logger.debug(f"Stream {stream_name} does not exist yet, skipping trim")
        groups = None

    skipped_groups: list[tuple[dict[str, Any], str]] = []
    for group in groups or []:
        if _parse_stream_id(group["last-delivered-id"]) == (0, 0):
            # Skip groups that haven't consumed anything
            skipped_groups.append((group, "it has not read any entries yet"))
            continue

        # Check if this group has any active (non-idle) consumers
        try:
            consumers = await redis_client.xinfo_consumers(stream_name, group["name"])
            if consumers and all(
                consumer["idle"] > idle_threshold_ms for consumer in consumers
            ):
                # All consumers in this group are idle beyond threshold
                reason = f"all {len(consumers)} consumers idle > {idle_threshold_ms}ms"
                logger.debug(
                    f"Skipping idle consumer group '{group['name']}' ({reason})"
                )
                skipped_groups.append((group, reason))
                continue
        except Exception as e:
            # If we can't check consumer idle times, include the group to be safe
            logger.debug(f"Unable to check consumers for group '{group['name']}': {e}")

        group_floor = group["last-delivered-id"]
        if group.get("pending"):
            # Entries that were delivered but not acknowledged are still waiting
            # to be retried, so the floor must not move past the oldest of them
            try:
                pending_summary = await redis_client.xpending(
                    stream_name, group["name"]
                )
            except Exception as e:
                logger.warning(
                    "Unable to check pending entries for consumer group %r on "
                    "stream %s, skipping trim: %s",
                    group["name"],
                    stream_name,
                    e,
                )
                return
            if pending_summary["min"]:
                group_floor = pending_summary["min"]

        floor_ids.append(group_floor)

    # Read the registry last. A subscription that opens after this snapshot
    # starts at the stream tail, at or beyond every position collected above.
    # Reading a newer group position afterwards could trim its live messages.
    readers_key = _ephemeral_readers_key(stream_name)
    active_reader_ids, raw_stale_readers = await redis_client.eval(
        _INSPECT_AND_EVICT_EPHEMERAL_READERS_SCRIPT,
        1,
        readers_key,
        str(idle_threshold_ms),
    )
    if groups is None:
        return

    for raw_last_id in active_reader_ids:
        floor_ids.append(
            raw_last_id.decode() if isinstance(raw_last_id, bytes) else raw_last_id
        )

    stale_ephemeral_readers: list[tuple[str, Optional[str], str]] = []
    for i in range(0, len(raw_stale_readers), 3):
        raw_name, raw_last_id, raw_reason = raw_stale_readers[i : i + 3]
        reader_name = raw_name.decode() if isinstance(raw_name, bytes) else raw_name
        reader_last_id_str = (
            raw_last_id.decode() if isinstance(raw_last_id, bytes) else raw_last_id
        )
        reason = raw_reason.decode() if isinstance(raw_reason, bytes) else raw_reason
        logger.debug(
            "Skipping stale ephemeral reader %r on stream %s (%s)",
            reader_name,
            stream_name,
            reason,
        )
        stale_ephemeral_readers.append(
            (reader_name, reader_last_id_str or None, reason)
        )

    if not floor_ids:
        logger.debug(f"No active consumer groups found for stream {stream_name}")
        return

    lowest_id = min(floor_ids, key=_parse_stream_id)

    if _parse_stream_id(lowest_id) == (0, 0):
        logger.debug(f"No messages have been delivered in stream {stream_name}")
        return

    for group, reason in skipped_groups:
        _warn_if_skipped_group_has_unprocessed_entries(stream_name, group, reason)

    for reader_name, reader_last_id, reason in stale_ephemeral_readers:
        if reader_last_id is not None and _parse_stream_id(
            lowest_id
        ) > _parse_stream_id(reader_last_id):
            logger.warning(
                "Excluding ephemeral reader %r (%s) from the trim floor of stream %s "
                "(last read %s, trimming to %s); entries it has not read may be trimmed",
                reader_name,
                reason,
                stream_name,
                reader_last_id,
                lowest_id,
            )

    # Trim the stream up to (but not including) the lowest ID
    # XTRIM with MINID removes all entries with IDs strictly lower than the given ID
    await redis_client.xtrim(stream_name, minid=lowest_id, approximate=False)


async def _cleanup_empty_consumer_groups(stream_name: str) -> None:
    """
    Removes consumer groups that have no active consumers and have consumed at least
    one message.

    Consumer groups with no consumers that have previously consumed messages are
    considered abandoned and can safely be deleted to prevent them from blocking
    stream trimming operations.

    Groups with last-delivered-id of "0-0" are skipped because they haven't consumed
    any messages yet - they may be newly created and waiting for consumers to be added.
    This prevents a race condition where a group is deleted before consumers can join.

    Args:
        stream_name: The name of the Redis stream to clean up groups for
    """
    redis_client: Redis = get_async_redis_client()

    try:
        groups = await redis_client.xinfo_groups(stream_name)
    except Exception as e:
        logger.debug(f"Unable to get consumer groups for stream {stream_name}: {e}")
        return

    for group in groups:
        try:
            # Skip groups that haven't consumed anything yet - they may be newly
            # created and waiting for consumers to be added
            if group["last-delivered-id"] == "0-0":
                continue

            consumers = await redis_client.xinfo_consumers(stream_name, group["name"])
            if not consumers and group["name"].startswith("ephemeral"):
                # No consumers in this group and it has consumed messages - it's abandoned
                logger.debug(f"Deleting empty consumer group '{group['name']}'")
                await redis_client.xgroup_destroy(stream_name, group["name"])
        except Exception as e:
            # If we can't check or delete, just continue
            logger.debug(f"Unable to cleanup group '{group['name']}': {e}")
