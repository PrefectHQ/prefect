from datetime import datetime
from typing import List, Optional, Sequence, Union
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.sql.elements import ColumnElement

import prefect.server.schemas as schemas
from prefect.server.database import PrefectDBInterface, db_injector, orm_models
from prefect.server.events import clients
from prefect.server.events.schemas import lifecycle
from prefect.server.utilities.database import greatest, least
from prefect.settings import get_current_settings
from prefect.types._datetime import now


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
    unleased: bool = False,
) -> bool:
    """
    Acquire slots on each of the given limits.

    Pass `unleased` when no lease will hold the slots, so a reset keeps them.
    """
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
            unleased_slots=least(db.ConcurrencyLimitV2.unleased_slots, active_slots)
            + (slots if unleased else 0),
            denied_slots=denied_slots,
        )
    ).execution_options(synchronize_session=False)

    result = await session.execute(query)
    return result.rowcount == len(concurrency_limit_ids)


@db_injector
async def bulk_decrement_active_slots(
    db: PrefectDBInterface,
    session: AsyncSession,
    concurrency_limit_ids: List[UUID],
    slots: int,
    occupancy_seconds: Optional[float] = None,
    acquired_at: Optional[datetime] = None,
    unleased: bool = False,
) -> bool:
    """
    Release slots on each of the given limits.

    Pass `acquired_at` when releasing a lease, so limits reset since then do not
    release slots the lease no longer holds. Pass `unleased` when releasing slots
    that were acquired without a lease.
    """
    active_slots = active_slots_after_decay(db)
    released_slots = greatest(0, active_slots - slots)
    if acquired_at:
        released_slots = sa.case(
            (db.ConcurrencyLimitV2.slots_reset_at > acquired_at, active_slots),
            else_=released_slots,
        )

    query = (
        sa.update(db.ConcurrencyLimitV2)
        .where(
            sa.and_(
                db.ConcurrencyLimitV2.id.in_(concurrency_limit_ids),
                db.ConcurrencyLimitV2.active == True,  # noqa
            )
        )
        .values(
            active_slots=released_slots,
            denied_slots=denied_slots_after_decay(db),
        )
    )

    if unleased:
        query = query.values(
            unleased_slots=greatest(0, db.ConcurrencyLimitV2.unleased_slots - slots)
        )

    if occupancy_seconds and slots > 0:
        occupancy_seconds_per_slot = max(
            occupancy_seconds / slots, MINIMUM_OCCUPANCY_SECONDS_PER_SLOT
        )

        sample_count = db.ConcurrencyLimitV2.limit * OCCUPANCY_SAMPLES_MULTIPLIER
        query = query.values(
            # Update the average occupancy seconds per slot as a weighted
            # average over the last `sample_count` samples.
            # Skip the update when limit <= 0 to avoid dividing by zero.
            avg_slot_occupancy_seconds=sa.case(
                (
                    db.ConcurrencyLimitV2.limit > 0,
                    db.ConcurrencyLimitV2.avg_slot_occupancy_seconds
                    + (occupancy_seconds_per_slot / sample_count)
                    - (db.ConcurrencyLimitV2.avg_slot_occupancy_seconds / sample_count),
                ),
                else_=db.ConcurrencyLimitV2.avg_slot_occupancy_seconds,
            ),
        )

    result = await session.execute(query)
    return result.rowcount == len(concurrency_limit_ids)


@db_injector
async def reset_active_slots(
    db: PrefectDBInterface, session: AsyncSession, concurrency_limit_id: UUID
) -> None:
    """
    Free a limit's leased slots and stop counting the leases that held them.

    Slots acquired without a lease are kept, since their release can't be told
    apart from the release of a slot acquired after the reset.
    """
    where = db.ConcurrencyLimitV2.id == concurrency_limit_id
    # Lock first, so the reset time is later than every lease acquired before it
    await session.execute(
        sa.select(db.ConcurrencyLimitV2.id).where(where).with_for_update()
    )
    await session.execute(
        sa.update(db.ConcurrencyLimitV2)
        .where(where)
        .values(
            active_slots=least(
                db.ConcurrencyLimitV2.unleased_slots, active_slots_after_decay(db)
            ),
            slots_reset_at=now("UTC"),
        )
    )


@db_injector
async def is_lease_counted(
    db: PrefectDBInterface,
    session: AsyncSession,
    concurrency_limit_ids: List[UUID],
    acquired_at: datetime,
) -> bool:
    """Whether any of a lease's limits has not been reset since it was acquired."""
    query = sa.select(
        sa.exists().where(
            db.ConcurrencyLimitV2.id.in_(concurrency_limit_ids),
            sa.or_(
                db.ConcurrencyLimitV2.slots_reset_at.is_(None),
                db.ConcurrencyLimitV2.slots_reset_at <= acquired_at,
            ),
        )
    )
    return bool(await session.scalar(query))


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
