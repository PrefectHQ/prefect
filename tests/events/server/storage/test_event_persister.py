import asyncio
import uuid
from datetime import timedelta
from typing import AsyncGenerator, Optional, Sequence
from uuid import UUID, uuid4
from zoneinfo import ZoneInfo

import pytest
import sqlalchemy as sa
from pydantic import ValidationError
from sqlalchemy.ext.asyncio import AsyncSession

from prefect._internal.testing import retry_asserts
from prefect.server.database import PrefectDBInterface, db_injector
from prefect.server.database.orm_models import ORMEventResource
from prefect.server.events.schemas.events import (
    ReceivedEvent,
    RelatedResource,
    Resource,
)
from prefect.server.events.services import event_persister
from prefect.server.events.storage.database import write_events
from prefect.server.utilities.messaging import CapturedMessage, Message, MessageHandler
from prefect.types import DateTime
from prefect.types._datetime import now

pytestmark = pytest.mark.clear_db


@db_injector
async def get_event(db: PrefectDBInterface, id: UUID) -> Optional[ReceivedEvent]:
    async with await db.session() as session:
        result = await session.execute(sa.select(db.Event).where(db.Event.id == id))
        event = result.scalar_one_or_none()

        if not event:
            return None

        return ReceivedEvent.model_validate(event)


async def get_resources(
    session: AsyncSession, event_id_filter: Optional[UUID], db: PrefectDBInterface
) -> Sequence["ORMEventResource"]:
    query = sa.select(db.EventResource).order_by(db.EventResource.resource_id)
    if event_id_filter:
        query = query.where(db.EventResource.event_id == event_id_filter)
    result = await session.execute(query)
    return result.scalars().all()


async def get_event_count(session: AsyncSession) -> int:
    result = await session.execute(sa.text("SELECT COUNT(*) FROM events"))
    return result.scalar() or 0


@pytest.fixture
async def event_persister_handler() -> AsyncGenerator[MessageHandler, None]:
    async with event_persister.create_handler(batch_size=1) as handler:
        yield handler


@pytest.fixture
def event() -> ReceivedEvent:
    return ReceivedEvent(
        occurred=now("UTC"),
        event="hello",
        resource={"prefect.resource.id": "my.resource.id", "label-1": "value-1"},
        related=[
            {
                "prefect.resource.id": "related-1",
                "prefect.resource.role": "role-1",
                "label-1": "value-1",
                "label-2": "value-2",
            },
            {
                "prefect.resource.id": "related-2",
                "prefect.resource.role": "role-1",
                "label-1": "value-3",
                "label-2": "value-4",
            },
            {
                "prefect.resource.id": "related-3",
                "prefect.resource.role": "role-2",
                "label-1": "value-5",
                "label-2": "value-6",
            },
        ],
        payload={"hello": "world"},
        received=DateTime(2022, 2, 3, 4, 5, 6, 7).astimezone(ZoneInfo("UTC")),
        id=uuid4(),
        follows=UUID("ffffffff-ffff-ffff-ffff-ffffffffffff"),
    )


@pytest.fixture
def event_with_many_related_resources() -> ReceivedEvent:
    return ReceivedEvent(
        occurred=now("UTC"),
        event="hello",
        resource=Resource(
            {"prefect.resource.id": "my.resource.id", "label-1": "value-1"}
        ),
        related=[
            RelatedResource(
                {
                    "prefect.resource.id": str(uuid.uuid4()),
                    "prefect.resource.role": "test.related",
                    "data": "test.data",
                }
            )
            for _ in range(99)
        ],
        payload={"hello": "world"},
        received=DateTime(2022, 2, 3, 4, 5, 6, 7).astimezone(ZoneInfo("UTC")),
        id=uuid4(),
        follows=UUID("ffffffff-ffff-ffff-ffff-ffffffffffff"),
    )


@pytest.fixture
def message(event: ReceivedEvent) -> Message:
    return CapturedMessage(
        data=event.model_dump_json().encode(),
        attributes={},
    )


@pytest.fixture
def message_with_many_related_resources(
    event_with_many_related_resources: ReceivedEvent,
) -> Message:
    return CapturedMessage(
        data=event_with_many_related_resources.model_dump_json().encode(),
        attributes={},
    )


@pytest.mark.db
async def test_start_and_stop_service():
    service = event_persister.EventPersister()
    service_task = asyncio.create_task(service.start())
    service.started_event = asyncio.Event()

    await service.started_event.wait()
    assert service.consumer_task is not None

    await service.stop()
    assert service.consumer_task is None

    await service_task


async def test_handling_message_writes_event(
    frozen_time: DateTime,
    event_persister_handler: MessageHandler,
    message: Message,
    session: AsyncSession,
    event: ReceivedEvent,
):
    await event_persister_handler(message)

    stored_event = await get_event(event.id)
    assert stored_event
    assert stored_event == ReceivedEvent(
        occurred=stored_event.occurred,  # avoid microsecond differences
        event="hello",
        resource={"prefect.resource.id": "my.resource.id", "label-1": "value-1"},
        related=[
            {
                "prefect.resource.id": "related-1",
                "prefect.resource.role": "role-1",
                "label-1": "value-1",
                "label-2": "value-2",
            },
            {
                "prefect.resource.id": "related-2",
                "prefect.resource.role": "role-1",
                "label-1": "value-3",
                "label-2": "value-4",
            },
            {
                "prefect.resource.id": "related-3",
                "prefect.resource.role": "role-2",
                "label-1": "value-5",
                "label-2": "value-6",
            },
        ],
        payload={"hello": "world"},
        received=DateTime(2022, 2, 3, 4, 5, 6, 7).astimezone(ZoneInfo("UTC")),
        id=event.id,
        follows=UUID("ffffffff-ffff-ffff-ffff-ffffffffffff"),
    )


async def test_handling_message_writes_event_resources(
    frozen_time: DateTime,
    db: PrefectDBInterface,
    event_persister_handler: MessageHandler,
    message: Message,
    session: AsyncSession,
    event: ReceivedEvent,
):
    await event_persister_handler(message)

    resources = await get_resources(session, event.id, db)
    primary, related_1, related_2, related_3 = resources

    for resource in resources:
        assert resource.occurred == event.occurred
        assert resource.event_id == event.id

    # Note: we're expecting the resource values to _not_ include the id and role, this
    # is to conserve space, since those are unpacked to columns for all resources

    assert primary.resource_id == "my.resource.id"
    assert primary.resource_role == ""
    assert primary.resource == {"label-1": "value-1"}

    assert related_1.resource_id == "related-1"
    assert related_1.resource_role == "role-1"
    assert related_1.resource == {"label-1": "value-1", "label-2": "value-2"}

    assert related_2.resource_id == "related-2"
    assert related_2.resource_role == "role-1"
    assert related_2.resource == {"label-1": "value-3", "label-2": "value-4"}

    assert related_3.resource_id == "related-3"
    assert related_3.resource_role == "role-2"
    assert related_3.resource == {"label-1": "value-5", "label-2": "value-6"}


async def test_handling_message_writes_event_resources_with_many_related_resources(
    frozen_time: DateTime,
    db: PrefectDBInterface,
    event_persister_handler: MessageHandler,
    message_with_many_related_resources: Message,
    session: AsyncSession,
    event_with_many_related_resources: ReceivedEvent,
):
    await event_persister_handler(message_with_many_related_resources)

    resources = await get_resources(session, event_with_many_related_resources.id, db)
    assert len(resources) == 100

    event = await get_event(event_with_many_related_resources.id)
    assert event
    assert event == event_with_many_related_resources


@pytest.fixture
def empty_message() -> Message:
    return CapturedMessage(
        data=None,
        attributes={},
    )


async def test_skips_empty_messages(
    event_persister_handler: MessageHandler,
    empty_message: Message,
    session: AsyncSession,
):
    before = await get_event_count(session)

    await event_persister_handler(empty_message)

    assert (await get_event_count(session)) == before


@pytest.fixture
def non_json_message() -> Message:
    return CapturedMessage(
        data=b"this ain't even JSON, y'all",
        attributes={},
    )


async def test_raises_for_non_json_messages(
    event_persister_handler: MessageHandler,
    non_json_message: Message,
    session: AsyncSession,
):
    before = await get_event_count(session)

    with pytest.raises(ValidationError):
        await event_persister_handler(non_json_message)

    assert (await get_event_count(session)) == before


@pytest.fixture
def non_event_message() -> Message:
    return CapturedMessage(
        data=b'{"something": "else"}',
        attributes={},
    )


async def test_raises_for_non_events(
    event_persister_handler: MessageHandler,
    non_event_message: Message,
    session: AsyncSession,
):
    before = await get_event_count(session)

    with pytest.raises(ValidationError):
        await event_persister_handler(non_event_message)

    assert (await get_event_count(session)) == before


async def test_sends_remaining_messages(
    event: ReceivedEvent,
    session: AsyncSession,
):
    async with event_persister.create_handler(
        batch_size=4,
        flush_every=timedelta(days=100),
    ) as handler:
        for _ in range(10):
            event.id = uuid4()
            message = CapturedMessage(
                data=event.model_dump_json().encode(),
                attributes={},
            )
            await handler(message)

    # The two remaining messages should get flushed when the service stops
    assert (await get_event_count(session)) == 10


async def test_flushes_messages_periodically(
    event: ReceivedEvent,
    session: AsyncSession,
):
    async with event_persister.create_handler(
        batch_size=5,
        flush_every=timedelta(seconds=0.001),
    ) as handler:
        for _ in range(9):
            event.id = uuid4()
            message = CapturedMessage(
                data=event.model_dump_json().encode(),
                attributes={},
            )
            await handler(message)

        await asyncio.sleep(0.1)  # this is 100x the time necessary

        # no matter how many batches this ended up being distributed over due to the
        # periodic flushes, we should definitely have flushed all of the records by here
        assert (await get_event_count(session)) == 9


async def test_periodic_flush_survives_cancelled_error_from_database(
    event: ReceivedEvent,
    session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
):
    """During a database outage, the driver can raise CancelledError from a
    write. That must not end periodic flushing or lose the batch."""
    call_count = 0

    async def cancelled_once_write_events(session, events):
        nonlocal call_count
        call_count += 1
        if call_count == 1:
            raise asyncio.CancelledError()
        return await write_events(session=session, events=events)

    monkeypatch.setattr(
        "prefect.server.events.services.event_persister.write_events",
        cancelled_once_write_events,
    )

    # batch_size is never reached, so only the periodic flush can persist events
    async with event_persister.create_handler(
        batch_size=100,
        flush_every=timedelta(seconds=0.01),
    ) as handler:
        first_id = event.id
        await handler(
            CapturedMessage(data=event.model_dump_json().encode(), attributes={})
        )

        async for attempt in retry_asserts(max_attempts=20, delay=0.1):
            with attempt:
                assert await get_event(first_id)

        event.id = uuid4()
        await handler(
            CapturedMessage(data=event.model_dump_json().encode(), attributes={})
        )

        # assert before exiting the context, since teardown also flushes
        async for attempt in retry_asserts(max_attempts=20, delay=0.1):
            with attempt:
                assert await get_event(event.id)

    assert call_count >= 3


async def test_shutdown_persists_batch_from_cancelled_periodic_flush(
    event: ReceivedEvent,
    session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
):
    """Shutdown cancels the periodic flush; a batch it was writing must still be
    persisted by the final flush."""
    write_started = asyncio.Event()
    call_count = 0

    async def hanging_once_write_events(session, events):
        nonlocal call_count
        call_count += 1
        if call_count == 1:
            write_started.set()
            await asyncio.sleep(100)
        return await write_events(session=session, events=events)

    monkeypatch.setattr(
        "prefect.server.events.services.event_persister.write_events",
        hanging_once_write_events,
    )

    async with event_persister.create_handler(
        batch_size=100,
        flush_every=timedelta(seconds=0.01),
    ) as handler:
        await handler(
            CapturedMessage(data=event.model_dump_json().encode(), attributes={})
        )
        await asyncio.wait_for(write_started.wait(), timeout=5)

    assert await get_event(event.id)


async def test_inline_flush_survives_cancelled_error_from_database(
    event: ReceivedEvent,
    session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
):
    """A CancelledError raised by the database during a batch-triggered flush
    must not escape the handler, since that would stop the consumer task that
    called it. The batch must be kept and persisted by a later flush."""
    call_count = 0

    async def cancelled_once_write_events(session, events):
        nonlocal call_count
        call_count += 1
        if call_count == 1:
            raise asyncio.CancelledError()
        return await write_events(session=session, events=events)

    monkeypatch.setattr(
        "prefect.server.events.services.event_persister.write_events",
        cancelled_once_write_events,
    )

    # batch_size=1 so every message flushes inline; the periodic flush never runs
    async with event_persister.create_handler(
        batch_size=1,
        flush_every=timedelta(days=100),
    ) as handler:
        first_id = event.id
        await handler(
            CapturedMessage(data=event.model_dump_json().encode(), attributes={})
        )

        event.id = uuid4()
        await handler(
            CapturedMessage(data=event.model_dump_json().encode(), attributes={})
        )

        # assert before exiting the context, since teardown also flushes
        assert await get_event(first_id)
        assert await get_event(event.id)

    assert call_count == 2


async def test_inline_flush_propagates_task_cancellation(
    event: ReceivedEvent,
    session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
):
    """Cancelling the task running a batch-triggered flush must still cancel it,
    and the batch it was writing must be persisted by the final flush."""
    write_started = asyncio.Event()
    call_count = 0

    async def hanging_once_write_events(session, events):
        nonlocal call_count
        call_count += 1
        if call_count == 1:
            write_started.set()
            await asyncio.sleep(100)
        return await write_events(session=session, events=events)

    monkeypatch.setattr(
        "prefect.server.events.services.event_persister.write_events",
        hanging_once_write_events,
    )

    async with event_persister.create_handler(
        batch_size=1,
        flush_every=timedelta(days=100),
    ) as handler:
        handling = asyncio.create_task(
            handler(
                CapturedMessage(data=event.model_dump_json().encode(), attributes={})
            )
        )
        await asyncio.wait_for(write_started.wait(), timeout=5)

        handling.cancel()
        with pytest.raises(asyncio.CancelledError):
            await handling

    assert await get_event(event.id)


@pytest.mark.db
async def test_drops_events_when_queue_is_full(
    event: ReceivedEvent,
    caplog: pytest.LogCaptureFixture,
):
    """When the queue is full, new events should be dropped with a warning."""
    async with event_persister.create_handler(
        batch_size=100,  # Don't trigger flush on batch size
        flush_every=timedelta(days=100),  # Don't trigger periodic flush
        queue_max_size=5,  # Small queue for testing
    ) as handler:
        # Fill the queue
        for _ in range(5):
            event.id = uuid4()
            message = CapturedMessage(
                data=event.model_dump_json().encode(), attributes={}
            )
            await handler(message)

        # This event should be dropped
        event.id = uuid4()
        dropped_event_id = event.id
        message = CapturedMessage(data=event.model_dump_json().encode(), attributes={})
        await handler(message)

    assert "Event queue full" in caplog.text
    assert str(dropped_event_id) in caplog.text


async def test_drops_events_after_max_flush_retries(
    event: ReceivedEvent,
    session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
):
    """After max_flush_retries consecutive failures, events should be dropped."""
    call_count = 0

    async def failing_write_events(*args, **kwargs):
        nonlocal call_count
        call_count += 1
        raise Exception("Simulated DB failure")

    monkeypatch.setattr(
        "prefect.server.events.services.event_persister.write_events",
        failing_write_events,
    )

    async with event_persister.create_handler(
        batch_size=1,
        flush_every=timedelta(days=100),
        max_flush_retries=3,
    ) as handler:
        for _ in range(3):
            event.id = uuid4()
            message = CapturedMessage(
                data=event.model_dump_json().encode(), attributes={}
            )
            await handler(message)  # Each triggers flush which fails

    assert call_count == 3
    assert "Max flush retries" in caplog.text
    assert "dropping" in caplog.text


async def test_successful_flush_resets_retry_counter(
    event: ReceivedEvent,
    session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
):
    """A successful flush should reset the consecutive failure counter."""
    call_count = 0

    async def sometimes_failing_write_events(session, events):
        nonlocal call_count
        call_count += 1
        if call_count <= 2:
            raise Exception("Simulated DB failure")
        return await write_events(session=session, events=events)

    monkeypatch.setattr(
        "prefect.server.events.services.event_persister.write_events",
        sometimes_failing_write_events,
    )

    async with event_persister.create_handler(
        batch_size=1,
        flush_every=timedelta(days=100),
        max_flush_retries=3,
    ) as handler:
        # Fail twice, then succeed on third attempt
        for _ in range(3):
            event.id = uuid4()
            message = CapturedMessage(
                data=event.model_dump_json().encode(), attributes={}
            )
            await handler(message)

    # Event should be persisted after retry succeeded
    assert (await get_event_count(session)) >= 1


async def test_event_with_null_bytes_does_not_drop_its_batch(
    event: ReceivedEvent,
    session: AsyncSession,
):
    """PostgreSQL rejects null bytes, and events are written in batches, so one
    event with a null byte must not keep the rest of its batch from being stored."""
    async with event_persister.create_handler(
        batch_size=10,
        flush_every=timedelta(days=100),
    ) as handler:
        for _ in range(9):
            event.id = uuid4()
            message = CapturedMessage(
                data=event.model_dump_json().encode(), attributes={}
            )
            await handler(message)

        event.id = uuid4()
        event.payload = {"stdout": "binary\x00output"}
        message = CapturedMessage(data=event.model_dump_json().encode(), attributes={})
        await handler(message)

    assert (await get_event_count(session)) == 10
    stored_event = await get_event(event.id)
    assert stored_event
    assert stored_event.payload == {"stdout": "binary\ufffdoutput"}


@pytest.mark.db
async def test_logs_warning_at_high_queue_capacity(
    event: ReceivedEvent,
    caplog: pytest.LogCaptureFixture,
):
    """Should log warning when queue reaches 80% capacity."""
    async with event_persister.create_handler(
        batch_size=100,  # Won't trigger flush
        flush_every=timedelta(days=100),
        queue_max_size=10,  # Small queue: 80% = 8 events
    ) as handler:
        # Fill to 90% capacity (9 events)
        for _ in range(9):
            event.id = uuid4()
            message = CapturedMessage(
                data=event.model_dump_json().encode(), attributes={}
            )
            await handler(message)

    # Final flush in __aexit__ should log the warning since queue > 80%
    assert "capacity" in caplog.text


async def test_event_persister_settings_have_correct_defaults():
    """Verify the new settings exist with correct default values."""
    from prefect.settings.context import get_current_settings

    settings = get_current_settings().server.services.event_persister
    assert settings.queue_max_size == 50_000
    assert settings.max_flush_retries == 5
