from datetime import timedelta
from typing import List, Optional, Sequence, Union
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.sql.elements import ColumnElement

import prefect.server.schemas as schemas
from prefect.server.database import PrefectDBInterface, db_injector, orm_models
from prefect.server.events import clients
from prefect.server.events.schemas import lifecycle
from prefect.server.utilities.database import (
    get_max_query_parameters,
    greatest,
    least,
)
from prefect.settings import get_current_settings
from prefect.types._datetime import now
from prefect.utilities.collections import batched_iterable


async def emit_concurrency_limit_v2_created_event(
    concurrency_limit: orm_models.ConcurrencyLimitV2,
) -> None:
    """Emit an event when a global concurrency limit is created."""
    async with clients.PrefectServerEventsClient() as events_client:
        await events_client.emit(
            lifecycle.concurrency_limit_v2_created_event(concurrency_limit, now("UTC"))
        )


async def emit_concurrency_limit_v2_updated_event(
    concurrency_limit: orm_models.ConcurrencyLimitV2,
) -> None:
    """Emit an event when a global concurrency limit is updated."""
    async with clients.PrefectServerEventsClient() as events_client:
        await events_client.emit(
            lifecycle.concurrency_limit_v2_updated_event(concurrency_limit, now("UTC"))
        )


async def emit_concurrency_limit_v2_deleted_event(
    concurrency_limit: orm_models.ConcurrencyLimitV2,
) -> None:
    """Emit an event when a global concurrency limit is deleted."""
    async with clients.PrefectServerEventsClient() as events_client:
        await events_client.emit(
            lifecycle.concurrency_limit_v2_deleted_event(concurrency_limit, now("UTC"))
        )


def active_slots_after_decay(db: PrefectDBInterface) -> ColumnElement[float]:
    # Active slots will decay at a rate of `slot_decay_per_second` per second.
    return greatest(
        0,
        db.ConcurrencyLimitV2.active_slots
        - sa.func.floor(
            db.ConcurrencyLimitV2.slot_decay_per_second
            * sa.func.date_diff_seconds(db.ConcurrencyLimitV2.updated)
        ),
    )


def denied_slots_after_decay(db: PrefectDBInterface) -> ColumnElement[float]:
    """
    Calculate denied_slots after applying decay.

    Denied slots decay at a rate of `slot_decay_per_second` per second if it's
    greater than 0 (rate limits), otherwise for concurrency limits it decays at
    a rate based on clamped `avg_slot_occupancy_seconds`.

    The clamping matches the retry-after calculation to prevent denied_slots from
    accumulating when clients retry faster than the unclamped decay rate.
    """
    settings = get_current_settings()

    # Determine max_wait based on limit name prefix
    max_wait_for_limit = sa.case(
        (
            db.ConcurrencyLimitV2.name.like("tag:%"),
            sa.literal(settings.server.tasks.tag_concurrency_slot_wait_seconds),
        ),
        else_=sa.literal(
            settings.server.concurrency.maximum_concurrency_slot_wait_seconds
        ),
    )

    # Clamp avg_slot_occupancy_seconds with minimum bound to prevent division by zero
    clamped_occupancy = greatest(
        sa.literal(MINIMUM_OCCUPANCY_SECONDS_PER_SLOT),
        least(
            sa.cast(db.ConcurrencyLimitV2.avg_slot_occupancy_seconds, sa.Float),
            max_wait_for_limit,
        ),
    )

    # Calculate decay rate: use slot_decay_per_second for rate limits,
    # use 1/clamped_occupancy for concurrency limits
    decay_rate_per_second = sa.case(
        (
            db.ConcurrencyLimitV2.slot_decay_per_second > 0.0,
            db.ConcurrencyLimitV2.slot_decay_per_second,  # Rate limits - no clamping
        ),
        else_=(1.0 / clamped_occupancy),  # Concurrency limits - use clamped value
    )

    return greatest(
        0,
        db.ConcurrencyLimitV2.denied_slots
        - sa.func.floor(
            decay_rate_per_second
            * sa.func.date_diff_seconds(db.ConcurrencyLimitV2.updated)
        ),
    )


# OCCUPANCY_SAMPLES_MULTIPLIER is used to determine how many samples to use when
# calculating the average occupancy seconds per slot.
OCCUPANCY_SAMPLES_MULTIPLIER = 2

# MINIMUM_OCCUPANCY_SECONDS_PER_SLOT is used to prevent the average occupancy
# from dropping too low and causing divide by zero errors.
MINIMUM_OCCUPANCY_SECONDS_PER_SLOT = 0.1


@db_injector
async def create_concurrency_limit(
    db: PrefectDBInterface,
    session: AsyncSession,
    concurrency_limit: Union[
        schemas.actions.ConcurrencyLimitV2Create, schemas.core.ConcurrencyLimitV2
    ],
) -> orm_models.ConcurrencyLimitV2:
    model = db.ConcurrencyLimitV2(**concurrency_limit.model_dump())

    session.add(model)
    await session.flush()

    await emit_concurrency_limit_v2_created_event(model)

    return model


@db_injector
async def read_concurrency_limit(
    db: PrefectDBInterface,
    session: AsyncSession,
    concurrency_limit_id: Optional[UUID] = None,
    name: Optional[str] = None,
) -> Union[orm_models.ConcurrencyLimitV2, None]:
    if not concurrency_limit_id and not name:
        raise ValueError("Must provide either concurrency_limit_id or name")

    where = (
        db.ConcurrencyLimitV2.id == concurrency_limit_id
        if concurrency_limit_id
        else db.ConcurrencyLimitV2.name == name
    )
    query = sa.select(db.ConcurrencyLimitV2).where(where)
    result = await session.execute(query)
    return result.scalar()


@db_injector
async def read_all_concurrency_limits(
    db: PrefectDBInterface,
    session: AsyncSession,
    limit: int,
    offset: int,
) -> Sequence[orm_models.ConcurrencyLimitV2]:
    query = sa.select(db.ConcurrencyLimitV2).order_by(db.ConcurrencyLimitV2.name)

    if offset is not None:
        query = query.offset(offset)
    if limit is not None:
        query = query.limit(limit)

    result = await session.execute(query)
    return result.scalars().unique().all()


@db_injector
async def update_concurrency_limit(
    db: PrefectDBInterface,
    session: AsyncSession,
    concurrency_limit: schemas.actions.ConcurrencyLimitV2Update,
    concurrency_limit_id: Optional[UUID] = None,
    name: Optional[str] = None,
) -> bool:
    current_concurrency_limit = await read_concurrency_limit(
        session, concurrency_limit_id=concurrency_limit_id, name=name
    )
    if not current_concurrency_limit:
        return False

    if not concurrency_limit_id and not name:
        raise ValueError("Must provide either concurrency_limit_id or name")

    where = (
        db.ConcurrencyLimitV2.id == concurrency_limit_id
        if concurrency_limit_id
        else db.ConcurrencyLimitV2.name == name
    )

    await session.execute(
        sa.update(db.ConcurrencyLimitV2)
        .where(where)
        .values(**concurrency_limit.model_dump(exclude_unset=True))
    )

    await session.refresh(current_concurrency_limit)
    await emit_concurrency_limit_v2_updated_event(current_concurrency_limit)
    return True


@db_injector
async def delete_concurrency_limit(
    db: PrefectDBInterface,
    session: AsyncSession,
    concurrency_limit_id: Optional[UUID] = None,
    name: Optional[str] = None,
) -> bool:
    if not concurrency_limit_id and not name:
        raise ValueError("Must provide either concurrency_limit_id or name")

    existing = await read_concurrency_limit(
        session, concurrency_limit_id=concurrency_limit_id, name=name
    )
    if existing is None:
        return False

    await emit_concurrency_limit_v2_deleted_event(existing)

    where = (
        db.ConcurrencyLimitV2.id == concurrency_limit_id
        if concurrency_limit_id
        else db.ConcurrencyLimitV2.name == name
    )
    await session.execute(sa.delete(db.ConcurrencyLimitV2).where(where))
    return True


@db_injector
async def bulk_read_concurrency_limits(
    db: PrefectDBInterface,
    session: AsyncSession,
    names: List[str],
) -> List[orm_models.ConcurrencyLimitV2]:
    # Get all existing concurrency limits in `names`.
    existing_query = sa.select(db.ConcurrencyLimitV2).where(
        db.ConcurrencyLimitV2.name.in_(names)
    )
    existing_limits = list((await session.execute(existing_query)).scalars().all())

    return existing_limits


@db_injector
async def bulk_increment_active_slots(
    db: PrefectDBInterface,
    session: AsyncSession,
    concurrency_limit_ids: List[UUID],
    slots: int,
) -> bool:
    active_slots = active_slots_after_decay(db)
    denied_slots = denied_slots_after_decay(db)

    query = (
        sa.update(db.ConcurrencyLimitV2)
        .where(
            sa.and_(
                db.ConcurrencyLimitV2.id.in_(concurrency_limit_ids),
                db.ConcurrencyLimitV2.active == True,  # noqa
                active_slots + slots <= db.ConcurrencyLimitV2.limit,
            )
        )
        .values(
            active_slots=active_slots + slots,
            denied_slots=denied_slots,
        )
    ).execution_options(synchronize_session=False)

    result = await session.execute(query)
    return result.rowcount == len(concurrency_limit_ids)


@db_injector
async def _bulk_decrement_active_slots_count(
    db: PrefectDBInterface,
    session: AsyncSession,
    concurrency_limit_ids: List[UUID],
    slots: int,
    occupancy_seconds: Optional[float] = None,
) -> int:
    if not concurrency_limit_ids:
        return 0

    batch_size = max(1, get_max_query_parameters() - 64)
    updated_rows = 0
    for id_batch in batched_iterable(concurrency_limit_ids, batch_size):
        query = (
            sa.update(db.ConcurrencyLimitV2)
            .where(
                sa.and_(
                    db.ConcurrencyLimitV2.id.in_(id_batch),
                    db.ConcurrencyLimitV2.active == True,  # noqa
                )
            )
            .values(
                active_slots=sa.case(
                    (active_slots_after_decay(db) - slots < 0, 0),
                    else_=active_slots_after_decay(db) - slots,
                ),
                denied_slots=denied_slots_after_decay(db),
            )
        )

        if occupancy_seconds:
            occupancy_seconds_per_slot = max(
                occupancy_seconds / slots, MINIMUM_OCCUPANCY_SECONDS_PER_SLOT
            )

            query = query.values(
                # Update the average occupancy seconds per slot as a weighted
                # average over the last `limit * OCCUPANCY_SAMPLE_MULTIPLIER` samples.
                avg_slot_occupancy_seconds=db.ConcurrencyLimitV2.avg_slot_occupancy_seconds
                + (
                    occupancy_seconds_per_slot
                    / (db.ConcurrencyLimitV2.limit * OCCUPANCY_SAMPLES_MULTIPLIER)
                )
                - (
                    db.ConcurrencyLimitV2.avg_slot_occupancy_seconds
                    / (db.ConcurrencyLimitV2.limit * OCCUPANCY_SAMPLES_MULTIPLIER)
                ),
            )

        result = await session.execute(query)
        updated_rows += result.rowcount

    return updated_rows


@db_injector
async def bulk_decrement_active_slots(
    db: PrefectDBInterface,
    session: AsyncSession,
    concurrency_limit_ids: List[UUID],
    slots: int,
    occupancy_seconds: Optional[float] = None,
) -> bool:
    updated_rows = await _bulk_decrement_active_slots_count(
        session=session,
        concurrency_limit_ids=concurrency_limit_ids,
        slots=slots,
        occupancy_seconds=occupancy_seconds,
    )
    return updated_rows == len(concurrency_limit_ids)


# A marker must outlive its orphaned run, which can stay non-terminal for weeks,
# and guard reaper retries and duplicate reapers.
# shortcut: markers reuse the `configuration` table (no migration) and a run
# orphaned for longer than 90 days falls back to the missing-lease release;
# replace with the durable SQL claim from formal/tla/deployment-concurrency
# once claim authority is implemented.
_LEASE_MARKER_PREFIX = "repossessed-concurrency-lease:"
_LEASE_MARKER_RETENTION = timedelta(days=90)


@db_injector
async def _has_inactive_concurrency_limits(
    db: PrefectDBInterface,
    session: AsyncSession,
    concurrency_limit_ids: List[UUID],
) -> bool:
    if not concurrency_limit_ids:
        return False
    batch_size = max(1, get_max_query_parameters() - 8)
    for id_batch in batched_iterable(concurrency_limit_ids, batch_size):
        has_inactive = await session.scalar(
            sa.select(
                sa.exists().where(
                    db.ConcurrencyLimitV2.id.in_(id_batch),
                    db.ConcurrencyLimitV2.active.is_(False),
                )
            )
        )
        if has_inactive:
            return True
    return False


@db_injector
async def mark_lease_repossessed(
    db: PrefectDBInterface,
    session: AsyncSession,
    lease_id: UUID,
) -> None:
    """
    Record, in the caller's transaction, that the repossessor reclaimed a
    lease's slots, so the record commits or rolls back with the decrement.
    The unique `key` makes a concurrent duplicate repossession fail.
    """
    session.add(db.Configuration(key=f"{_LEASE_MARKER_PREFIX}{lease_id}", value={}))
    await session.flush()


@db_injector
async def is_lease_repossessed(
    db: PrefectDBInterface, session: AsyncSession, lease_id: UUID
) -> bool:
    """Return whether the repossessor already reclaimed a lease's slots."""
    result = await session.execute(
        sa.select(db.Configuration.id).where(
            db.Configuration.key == f"{_LEASE_MARKER_PREFIX}{lease_id}"
        )
    )
    return result.first() is not None


@db_injector
async def delete_expired_repossessed_lease_markers(
    db: PrefectDBInterface,
    session: AsyncSession,
    limit: Optional[int] = None,
) -> int:
    """Delete repossession markers older than their retention window."""
    # Markers are never updated, so `updated` equals `created` and uses ix_configuration__updated.
    cutoff = now("UTC") - _LEASE_MARKER_RETENTION
    max_batch = max(1, get_max_query_parameters() - 8)
    batch_size = (
        max(1, min(limit, max_batch)) if limit is not None else min(500, max_batch)
    )
    deleted = 0
    while limit is None or deleted < limit:
        step = batch_size if limit is None else min(batch_size, limit - deleted)
        ids = list(
            (
                await session.execute(
                    sa.select(db.Configuration.id)
                    .where(
                        db.Configuration.key.startswith(_LEASE_MARKER_PREFIX),
                        db.Configuration.updated < cutoff,
                    )
                    .limit(step)
                )
            )
            .scalars()
            .all()
        )
        if not ids:
            break
        await session.execute(
            sa.delete(db.Configuration).where(db.Configuration.id.in_(ids))
        )
        deleted += len(ids)
        if len(ids) < step:
            break
    return deleted


@db_injector
async def bulk_update_denied_slots(
    db: PrefectDBInterface,
    session: AsyncSession,
    concurrency_limit_ids: List[UUID],
    slots: int,
) -> bool:
    query = (
        sa.update(db.ConcurrencyLimitV2)
        .where(
            sa.and_(
                db.ConcurrencyLimitV2.id.in_(concurrency_limit_ids),
                db.ConcurrencyLimitV2.active == True,  # noqa
            )
        )
        .values(denied_slots=denied_slots_after_decay(db) + slots)
    )

    result = await session.execute(query)
    return result.rowcount == len(concurrency_limit_ids)
