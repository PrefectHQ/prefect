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

from pydantic import BeforeValidator, Field
from pydantic_core import from_json, to_json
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
        PREFECT_REDIS_MESSAGING_CONSUMER_TRIM_MIN_AGE=300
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
    trim_min_age: TimeDelta = Field(default=timedelta(minutes=5), ge=timedelta(0))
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
        # Deduplicated messages that Redis has not accepted yet
        self._unsent: list[RedisStreamsMessage] = []
        self._flush_lock = asyncio.Lock()

        if self.publish_every is not None:
            interval = self.publish_every.total_seconds()

            async def _publish_periodically() -> None:
                while True:
                    await asyncio.sleep(interval)
                    try:
                        await asyncio.shield(self._publish_current_batch())
                    except Exception:
                        logger.exception(
                            "Failed to publish messages to %r, retrying in %s seconds",
                            self.topic,
                            interval,
                        )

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
                await self.cache.forget_duplicates(
                    self.deduplicate_by, self._unsent + self._batch
                )
            raise

    async def publish_data(self, data: bytes, attributes: dict[str, Any]):
        if not hasattr(self, "_batch"):
            raise RuntimeError("Use this publisher as an async context manager")

        # Reject attributes that can't be serialized before they are queued. A flush
        # would fail on them every time and hold back the messages behind them.
        to_json(attributes, inf_nan_mode="null")
        self._batch.append(RedisStreamsMessage(data=data, attributes=attributes))
        if len(self._batch) >= self.batch_size:
            await asyncio.shield(self._publish_current_batch())

    async def _publish_current_batch(self) -> None:
        async with self._flush_lock:
            # Take ownership of the batch before awaiting so that messages
            # published while this flush is in flight land in a fresh batch.
            batch, self._batch = self._batch, []

            if batch and self.deduplicate_by:
                try:
                    to_publish = await self.cache.without_duplicates(
                        self.deduplicate_by, batch
                    )
                except BaseException:
                    self._batch[:0] = batch
                    raise
            else:
                to_publish = batch

            # Messages stay in `_unsent` until Redis accepts them, so the next
            # flush retries them without checking them for duplicates again.
            self._unsent.extend(to_publish)
            while self._unsent:
                message = self._unsent[0]
                await self._client.xadd(
                    self.stream,
                    {
                        "data": message.data,
                        "attributes": to_json(message.attributes, inf_nan_mode="null"),
                    },
                )
                self._unsent.pop(0)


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
        entries_read: int = 0,
        subscribed_at: float | None = None,
    ):
        settings = RedisMessagingConsumerSettings()

        self.topic = topic
        self.name = name or topic
        self.stream = _stream_key(topic)
        self.group = group or topic  # Use topic as default group name
        self.block = block if block is not None else settings.block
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
        self._read_batch_size: Optional[int] = read_batch_size
        self.use_consumer_group = use_consumer_group
        self._entries_read = entries_read
        self._min_age = settings.trim_min_age.total_seconds()
        self._check_after = (
            subscribed_at + self._min_age if subscribed_at is not None else 0.0
        )
        self.on_gap: Callable[[], None] | None = None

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

    async def _run_without_consumer_group(
        self, handler: MessageHandler, redis_client: Redis
    ) -> None:
        last_id = self.starting_message_id

        while True:
            read_started = time.monotonic()
            stream_entries = await redis_client.xread(
                streams={self.stream: last_id},
                count=self._read_batch_size,
                block=int(self.block.total_seconds() * 1000),
            )

            if not stream_entries:
                # An empty read also tells us we caught up, even on a quiet topic.
                self._check_after = read_started + self._min_age
                await self._trim_stream_if_necessary(last_id)
                continue

            # Check before dispatch so later events cannot advance a client's
            # replay cursor past a gap. Only event distributors need this.
            if self.on_gap and time.monotonic() >= self._check_after:
                checked_at = time.monotonic()
                info = await redis_client.xinfo_stream(self.stream)
                if "entries-added" in info:
                    # This broker only removes entries from the front.
                    trimmed = info["entries-added"] - info["length"]
                    if trimmed > self._entries_read:
                        self.on_gap()
                        # A trim can race XREAD. Re-read the retained prefix
                        # from the same baseline instead of counting it twice.
                        self._entries_read = trimmed
                        self.starting_message_id = last_id = "0-0"
                        continue
                elif info["first-entry"] and _parse_stream_id(
                    info["first-entry"][0]
                ) > _parse_stream_id(last_id):
                    # Before Redis 7 we can only tell the cursor disappeared.
                    self.on_gap()

                # Even if we're slightly behind, skip checks until the next
                # unread ID could expire. Redis assigns IDs in increasing order.
                last_ms, _ = _parse_stream_id(stream_entries[0][1][-1][0])
                lag = max(0, await _redis_time_ms(redis_client) - last_ms) / 1000
                self._check_after = checked_at + self._min_age - lag

            for _, messages in stream_entries:
                for message_id, message in messages:
                    self._entries_read += 1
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
                        await self._trim_stream_if_necessary(last_id)
                        return
                    except Exception:
                        logger.exception(
                            "Error handling message %s in consumer %s, continuing",
                            message_id,
                            self.name,
                        )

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
                delay = exponential_backoff_with_jitter(attempt, base_delay, max_delay)
                logger.warning(
                    f"Redis connection error in consumer {self.name}, "
                    f"reconnecting in {delay:.1f}s (attempt {attempt + 1}): {e}"
                )

                # Clear cached clients to force fresh connections
                await clear_cached_clients()

                await asyncio.sleep(delay)
                attempt += 1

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
            attributes=from_json(message["attributes"], allow_inf_nan=False),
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

    subscribed_at = time.monotonic()
    try:
        stream_info = await redis_client.xinfo_stream(source_stream)
        starting_message_id = stream_info["last-generated-id"]
        entries_read = stream_info.get("entries-added", 0)
    except ResponseError as exc:
        if not _is_missing_stream_error(exc):
            raise
        starting_message_id = "0-0"
        entries_read = 0

    # Ephemeral subscribers only need live messages from this point forward; they do
    # not need durable consumer-group state. Using XREAD avoids leaking Redis
    # consumer groups when a process is killed before context manager cleanup runs.
    yield {
        "topic": source,
        "name": name,
        "starting_message_id": starting_message_id,
        "use_consumer_group": False,
        "entries_read": entries_read,
        "subscribed_at": subscribed_at,
    }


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


async def _redis_time_ms(redis_client: Redis) -> int:
    """Use the same clock as Redis stream IDs, independent of the client host."""
    seconds, micros = await redis_client.time()
    return seconds * 1000 + micros // 1000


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
    acknowledged) entry if it has one, otherwise its last-delivered-id. This
    function also keeps a minimum window of recent entries for live readers.
    A slow non-group reader cannot pin the stream beyond that window.

    Consumer groups with all consumers idle beyond the configured threshold, and
    groups that have not read anything yet, are excluded from the trimming
    calculation to prevent inactive groups from blocking stream trimming.

    Args:
        stream_name: The name of the Redis stream to trim
        latest_delivered_id: The latest ID delivered to a non-consumer-group reader.
    """
    redis_client: Redis = get_async_redis_client()
    settings = RedisMessagingConsumerSettings()
    idle_threshold_ms = int(settings.trim_idle_threshold.total_seconds() * 1000)

    floor_ids: list[str] = []
    # Get information about all consumer groups for this stream
    try:
        groups = await redis_client.xinfo_groups(stream_name)
    except ResponseError as exc:
        if not _is_missing_stream_error(exc):
            raise
        # Nothing has been published to this stream yet, so there is nothing to trim
        logger.debug(f"Stream {stream_name} does not exist yet, skipping trim")
        return
    if not groups:
        logger.debug(f"No consumer groups found for stream {stream_name}")
        if not latest_delivered_id:
            return

    skipped_groups: list[tuple[dict[str, Any], str]] = []
    for group in groups:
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

    if not floor_ids and latest_delivered_id:
        # Without active groups, retain the tail so XREAD wakes up even if
        # the entire unread backlog expired. A slow reader cannot pin it.
        info = await redis_client.xinfo_stream(stream_name)
        floor_ids.append(info["last-generated-id"])

    if not floor_ids:
        logger.debug(f"No active consumer groups found for stream {stream_name}")
        return

    if settings.trim_min_age > timedelta(0):
        age_ms = int(settings.trim_min_age.total_seconds() * 1000)
        cutoff = max(0, await _redis_time_ms(redis_client) - age_ms)
        floor_ids.append(f"{cutoff}-0")

    lowest_id = min(floor_ids, key=_parse_stream_id)

    if _parse_stream_id(lowest_id) == (0, 0):
        logger.debug(f"No messages have been delivered in stream {stream_name}")
        return

    for group, reason in skipped_groups:
        _warn_if_skipped_group_has_unprocessed_entries(stream_name, group, reason)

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
