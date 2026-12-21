"""
The triggers consumer watches events streaming in from the event bus and decides whether
to act on them based on the automations that users have set up.
"""

import asyncio
import fnmatch
from collections import defaultdict
from contextlib import AsyncExitStack, asynccontextmanager
from contextvars import ContextVar
from datetime import timedelta
from typing import (
    TYPE_CHECKING,
    AsyncGenerator,
    Collection,
    Dict,
    List,
    Optional,
    Tuple,
)
from uuid import NAMESPACE_URL, UUID, uuid5

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession
from typing_extensions import Literal, TypeAlias

import prefect.types._datetime
from prefect._internal.retries import retry_async_fn
from prefect._internal.schemas.serializers import from_json
from prefect._internal.uuid7 import uuid7
from prefect.logging import get_logger
from prefect.server.database import PrefectDBInterface, db_injector
from prefect.server.events import messaging
from prefect.server.events.actions import ServerActionTypes
from prefect.server.events.models import automation_held_events
from prefect.server.events.models.automations import (
    AUTOMATION_CHANGES_CHANNEL,
    AutomationChangeEvent,
    automations_session,
    read_automation,
)
from prefect.server.events.models.composite_trigger_child_firing import (
    acquire_composite_trigger_lock,
    clear_child_firings,
    clear_old_child_firings,
    get_child_firings,
    upsert_child_firing,
)
from prefect.server.events.ordering import (
    PRECEDING_EVENT_LOOKBACK,
    EventArrivedEarly,
    get_triggers_causal_ordering,
)
from prefect.server.events.schemas.automations import (
    Automation,
    CompositeTrigger,
    EventTrigger,
    Firing,
    Posture,
    Trigger,
    TriggeredAction,
    TriggerState,
)
from prefect.server.events.schemas.events import ReceivedEvent
from prefect.server.utilities.messaging import Message, MessageHandler
from prefect.server.utilities.postgres_listener import (
    get_pg_notify_connection,
    pg_listen,
)
from prefect.settings import PREFECT_EVENTS_EXPIRED_BUCKET_BUFFER
from prefect.settings.context import get_current_settings

if TYPE_CHECKING:
    import logging

    from prefect.server.database.orm_models import ORMAutomationBucket


logger: "logging.Logger" = get_logger(__name__)

AutomationID: TypeAlias = UUID
TriggerID: TypeAlias = UUID
AutomationStateSnapshot: TypeAlias = Tuple[
    Optional[prefect.types._datetime.DateTime], int
]


AUTOMATION_BUCKET_BATCH_SIZE = 500

# How long a process that has not handled any events waits before assuming that it is
# caught up with the event stream
EVENTS_CLOCK_IDLE_THRESHOLD = timedelta(seconds=30)


async def evaluate(
    session: AsyncSession,
    trigger: EventTrigger,
    bucket: "ORMAutomationBucket",
    now: prefect.types._datetime.DateTime,
    triggering_event: Optional[ReceivedEvent],
) -> "ORMAutomationBucket | None":
    """Evaluates an Automation, either triggered by a specific event or proactively
    on a time interval.  Evaluating a Automation updates the associated counters for
    each automation, and will fire the associated action if it has met the threshold."""
    automation = trigger.automation

    logging_context = {
        "automation": automation.id,
        "trigger": trigger.id,
        "bucketing_key": bucket.bucketing_key,
        "bucket_start": bucket.start,
        "bucket_end": bucket.end,
        "bucket_initial_count": bucket.count,
        "bucket_last_operation": bucket.last_operation,
        "now": now,
        "triggering_event": (
            {
                "id": triggering_event.id,
                "event": triggering_event.event,
            }
            if triggering_event
            else None
        ),
    }

    # Implementation notes:
    #
    # This triggering algorithm maintains an invariant that there is exactly one
    # time-based "bucket" open and collecting events for each automation at a time. When
    # an event comes in that matches the automation, one of four things can happen:
    #
    # 1. The event would have matched an older bucket that has either expired or has
    #    already filled up, and thus is no longer relevant;
    # 2. The event matches the current bucket, but the bucket does not meet its
    #    threshold yet;
    # 3. The event matches the current bucket, causes it to meet the the threshold, so
    #    we fire immediately and advance the bucket to the next time period.
    # 4. The event matches the current bucket, but the event is for a future time after
    #    the current bucket has expired, so we will start the new bucket and re-evaluate
    #
    # Automations are also evaluated proactively without an event to see if they have
    # met their proactive threshold (where not enough events have happened in the time
    # period)

    # If there was a triggering event, then we need to "spend" this count somewhere,
    # either in the currently open bucket or in the next time period's bucket
    count = 1 if triggering_event else 0

    if now < bucket.start:
        # This is an older out-of-order message or a redundant event for a reactive
        # trigger that has has already fired, so it should not should not affect the
        # current bucket.  We can safely ignore this event/timestamp entirely.  Case #1
        # from the implementation notes above.
        logger.debug(
            "Automation %s (%r) trigger %s got a late event for keys (%r)",
            automation.id,
            automation.name,
            trigger.id,
            bucket.bucketing_key,
            extra=logging_context,
        )
        return bucket

    # increment_bucket replaces the bucket's last_event, and the proactive same-event
    # reset below may keep the one it replaced as the next window's firing context.
    previous_last_event = bucket.last_event

    if count and (trigger.immediate or bucket.start <= now < bucket.end):
        # we are still within the automation time period, so spend the count in the
        # current bucket
        bucket = await increment_bucket(session, bucket, count, triggering_event)
        count = 0

    # Reactive automations will fire "eagerly", meaning they will fire as _soon_ as the
    # threshold is reached, then wait for the rest of their time period before
    # firing again.  This is done by creating a new bucket in the future after the
    # trigger has fired.

    # Proactive automations must wait until the whole bucket has expired before they can
    # fire, because we can't know if we'll get one late event just in time to cause the
    # automation _not_ to fire.

    ready_to_fire = trigger.posture == Posture.Reactive or bucket.end <= now
    meets_threshold = trigger.meets_threshold(bucket.count)

    if ready_to_fire and meets_threshold:
        logger.debug(
            (
                "Automation %s (%r) trigger %s triggered for keys (%r) %s, "
                "having occurred %s times between %s and %s"
            ),
            automation.id,
            automation.name,
            trigger.id,
            bucket.bucketing_key,
            "reactively" if triggering_event else "proactively",
            bucket.count,
            bucket.start,
            bucket.end,
            extra=logging_context,
        )

        firing = Firing(
            trigger=trigger,
            trigger_states={TriggerState.Triggered},
            triggered=prefect.types._datetime.now("UTC"),
            triggering_labels={
                label: value
                for label, value in zip(sorted(trigger.for_each), bucket.bucketing_key)
            },
            triggering_event=triggering_event or bucket.last_event,
        )

        await fire(session, firing, is_reactive=triggering_event is not None)

        # when acting, remove the current bucket from the database immediately to avoid
        # potentially double-acting in the case of a crash between now and the next
        # time we backup buckets to the database
        await remove_bucket(session, bucket)

    elif now < bucket.end:
        # We didn't fire this time, and also the bucket still has more time, so leave
        # before setting up a new future bucket.  Case #2 from the implementation notes
        # above.
        logger.debug(
            "Automation %s (%r) trigger %s has more time for keys (%r)",
            automation.id,
            automation.name,
            trigger.id,
            bucket.bucketing_key,
            extra={
                **logging_context,
                "ready_to_fire": ready_to_fire,
                "meets_threshold": meets_threshold,
            },
        )

        # Special case of a proactive trigger for which the same event satisfies
        # both `after` and `expect`.  For example, using flow run heartbeats for crash
        # detection, after the first heartbeat we expect a subsequent heartbeat or
        # terminal state within a given time.
        #
        # If we've already reached the proactive threshold, we need to remove the
        # current bucket and start a new one for the latest event.
        #
        # The new window counts its `expect`-only events, such as a terminal flow
        # run state that races the final heartbeat, from the held events, because
        # every one of them is held whatever order they were evaluated in.  The
        # count in the current bucket cannot be split by when each event occurred.
        if (
            triggering_event
            and trigger.posture == Posture.Proactive
            and not meets_threshold
            and trigger.starts_after(triggering_event.event)
            and trigger.expects(triggering_event.event)
        ):
            await remove_bucket(session, bucket)

            last_event = triggering_event
            if (
                previous_last_event
                and trigger.expects(previous_last_event.event)
                and not trigger.starts_after(previous_last_event.event)
                and previous_last_event.occurred >= triggering_event.occurred
            ):
                last_event = previous_last_event

            return await start_new_bucket(
                session,
                trigger,
                bucketing_key=bucket.bucketing_key,
                start=triggering_event.occurred,
                end=triggering_event.occurred + trigger.within,
                count=0,
                last_event=last_event,
            )

        return bucket
    else:
        # Case #2 from the implementation notes above.
        logger.debug(
            "Automation %s (%r) trigger %s not ready to fire for keys (%r)",
            automation.id,
            automation.name,
            trigger.id,
            bucket.bucketing_key,
            extra={
                **logging_context,
                "ready_to_fire": ready_to_fire,
                "meets_threshold": meets_threshold,
                "bucket_current_count": bucket.count,
            },
        )

    # We are now outside of the automation's time period or we triggered this
    # time.  That means it's time to start a new bucket for the next possible time
    # window (if this automation does not require an event to start `after`):
    if trigger.after:
        # remove the bucket because it should only get re-created if we see another
        # appropriate starting event
        return await remove_bucket(session, bucket)
    else:
        if trigger.within == timedelta(seconds=0):
            return None

        start = prefect.types._datetime.create_datetime_instance(max(bucket.end, now))
        end = start + trigger.within

        # If we're processing a reactive trigger and leaving the function with a count
        # that we've just spent in the bucket for the next time window, it means that we
        # just processed an event that was in the future. It's possible that this event
        # was sufficient enough to cause the trigger to fire, so we need to evaluate one
        # more time to see if that's the case.  This is case #4 from the implementation
        # notes above.
        if trigger.posture == Posture.Reactive and count > 0:
            bucket = await start_new_bucket(
                session,
                trigger,
                bucketing_key=tuple(bucket.bucketing_key),
                start=start,
                end=end,
                count=0,
            )
            return await evaluate(session, trigger, bucket, now, triggering_event)
        else:
            return await start_new_bucket(
                session,
                trigger,
                bucketing_key=tuple(bucket.bucketing_key),
                start=start,
                end=end,
                count=count,
            )


async def fire(
    session: AsyncSession,
    firing: Firing,
    *,
    completing_trigger_id: UUID | None = None,
    is_reactive: bool = True,
) -> None:
    completing_trigger_id = completing_trigger_id or firing.trigger.id
    if isinstance(firing.trigger.parent, Automation):
        await act(
            firing,
            completing_trigger_id=completing_trigger_id,
            is_reactive=is_reactive,
        )
    elif isinstance(firing.trigger.parent, CompositeTrigger):
        await evaluate_composite_trigger(
            session,
            firing,
            completing_trigger_id=completing_trigger_id,
            is_reactive=is_reactive,
        )
    else:
        raise NotImplementedError(
            f"Cannot fire {firing} with parent trigger type {type(firing.trigger.parent)}"
        )


async def evaluate_composite_trigger(
    session: AsyncSession,
    firing: Firing,
    *,
    completing_trigger_id: UUID | None = None,
    is_reactive: bool = True,
) -> None:
    automation = firing.trigger.automation
    completing_trigger_id = completing_trigger_id or firing.trigger.id

    assert isinstance(firing.trigger.parent, CompositeTrigger)
    trigger: CompositeTrigger = firing.trigger.parent

    # If we only need to see 1 child firing,
    # then the parent trigger can fire immediately.
    if trigger.num_expected_firings == 1:
        logger.info(
            "Automation %s (%r) %s trigger %s fired (shortcut)",
            automation.id,
            automation.name,
            trigger.type,
            trigger.id,
            extra={
                "automation": automation.id,
                "trigger": trigger.id,
                "trigger_type": trigger.type,
                "firings": firing.id,
            },
        )
        await fire(
            session,
            Firing(
                trigger=trigger,
                trigger_states={TriggerState.Triggered},
                triggered=prefect.types._datetime.now("UTC"),
                triggering_firings=[firing],
                triggering_event=firing.triggering_event,
            ),
            completing_trigger_id=completing_trigger_id,
            is_reactive=is_reactive,
        )
        return

    # Acquire an advisory lock to serialize concurrent evaluations for this
    # compound trigger. This prevents a race condition where multiple child
    # triggers fire concurrently and neither transaction sees both firings.
    await acquire_composite_trigger_lock(session, trigger)

    # If we're only looking within a certain time horizon, remove any older firings that
    # should no longer be considered as satisfying this trigger
    if trigger.within is not None:
        await clear_old_child_firings(
            session, trigger, firing.triggered - trigger.within
        )

    # Otherwise we need N child firings. We'll upsert this firing and then check
    # what the current state of the world is. If we have enough firings, we'll
    # fire the parent trigger.
    await upsert_child_firing(session, firing)
    firings: list[Firing] = [
        cf.child_firing for cf in await get_child_firings(session, trigger)
    ]
    firing_ids: set[UUID] = {f.id for f in firings}

    # If our current firing no longer exists when we read firings
    # another firing has superseded it, and we should defer to that one
    if firing.id not in firing_ids:
        return

    if trigger.ready_to_fire(firings):
        logger.info(
            "Automation %s (%r) %s trigger %s fired",
            automation.id,
            automation.name,
            trigger.type,
            trigger.id,
            extra={
                "automation": automation.id,
                "trigger": trigger.id,
                "trigger_type": trigger.type,
                "firings": ",".join(str(f.id) for f in firings),
            },
        )

        # Clear by firing id, and only proceed if we won the race to claim them.
        # This prevents double-firing when multiple workers evaluate concurrently.
        deleted_ids = await clear_child_firings(
            session, trigger, firing_ids=list(firing_ids)
        )

        if deleted_ids != firing_ids:
            logger.debug(
                "Composite trigger %s skipped fire; expected to delete %s firings, "
                "actually deleted %s (another worker likely claimed them)",
                trigger.id,
                len(firing_ids),
                len(deleted_ids),
                extra={
                    "automation": automation.id,
                    "trigger": trigger.id,
                    "expected_firing_ids": sorted(str(f) for f in firing_ids),
                    "deleted_firing_ids": sorted(str(f) for f in deleted_ids),
                },
            )
            return

        child_idempotency_id = (
            completing_trigger_id
            if trigger.num_expected_firings < len(trigger.triggers)
            else trigger.id
        )
        await fire(
            session,
            Firing(
                trigger=trigger,
                trigger_states={TriggerState.Triggered},
                triggered=prefect.types._datetime.now("UTC"),
                triggering_firings=firings,
                triggering_event=firing.triggering_event,
            ),
            completing_trigger_id=child_idempotency_id,
            is_reactive=is_reactive,
        )


# Counts how many times a given `(automation_id, idempotency_trigger_id, trigger_states)`
# has fired during a single `reactive_evaluation(event)` delivery so that multiple
# legitimate completions sharing the same trigger ID (such as interleaved
# `require="any"` subtrees inside a multi-child `require="all"` composite) receive
# distinct deterministic invocation IDs while redeliveries produce the same sequence.
_reactive_firing_counts: ContextVar[Optional[Dict[Tuple[UUID, UUID, str], int]]] = (
    ContextVar("_reactive_firing_counts", default=None)
)


def _idempotency_trigger_id(firing: Firing) -> UUID:
    """Return the trigger ID that identifies a firing for idempotency when
    `act()` is called without an explicit `completing_trigger_id`."""
    current = firing
    triggering_event_id = (
        firing.triggering_event.id if firing.triggering_event is not None else None
    )
    while (
        isinstance(current.trigger, CompositeTrigger)
        and (
            current.trigger.num_expected_firings == 1
            or current.trigger.num_expected_firings < len(current.trigger.triggers)
        )
        and current.triggering_firings
    ):
        matching = [
            child
            for child in current.triggering_firings
            if triggering_event_id is not None
            and child.triggering_event is not None
            and child.triggering_event.id == triggering_event_id
        ]
        if not matching:
            break
        current = max(
            enumerate(matching), key=lambda pair: (pair[1].triggered, pair[0])
        )[1]
    return current.trigger.id


def _triggered_action_id(
    firing: Firing,
    action_index: int,
    *,
    trigger_id: UUID | None = None,
    occurrence: int = 0,
    is_reactive: bool = True,
) -> UUID:
    """Derive a deterministic invocation ID for reactive event-driven firings so
    that redelivered events produce the same `TriggeredAction.id` and idempotency
    key. Proactive firings always receive a fresh `uuid7()`."""
    if not is_reactive or firing.triggering_event is None:
        return uuid7()

    effective_trigger_id = trigger_id or _idempotency_trigger_id(firing)
    trigger_states = ",".join(sorted(s.value for s in firing.trigger_states))
    return uuid5(
        NAMESPACE_URL,
        f"prefect:triggered-action:{firing.trigger.automation.id}:"
        f"{effective_trigger_id}:{trigger_states}:{firing.triggering_event.id}:"
        f"{occurrence}:{action_index}",
    )


async def act(
    firing: Firing,
    *,
    completing_trigger_id: UUID | None = None,
    is_reactive: bool = True,
) -> None:
    """Given a Automation that has been triggered, the triggering labels and event
    (if there was one), publish an action for the `actions` service to process."""
    automation = firing.trigger.automation

    state_change_events: Dict[TriggerState, ReceivedEvent] = {
        trigger_state: firing.trigger.create_automation_state_change_event(
            firing=firing,
            trigger_state=trigger_state,
        )
        for trigger_state in sorted(firing.trigger_states, key=list(TriggerState).index)
    }
    await messaging.publish(state_change_events.values())

    # Determine the primary state change event ID for linking action events back to
    # the automation.triggered or automation.resolved event. Prefer Triggered over
    # Resolved when both are present.
    primary_state_change_event = state_change_events.get(
        TriggerState.Triggered
    ) or state_change_events.get(TriggerState.Resolved)
    primary_state_change_event_id = (
        primary_state_change_event.id if primary_state_change_event else None
    )

    # By default, all `automation.actions` are fired. Each tuple contains:
    # (triggering_event, action, automation_triggered_event_id)
    source_actions: List[
        Tuple[Optional[ReceivedEvent], ServerActionTypes, UUID | None]
    ] = [
        (firing.triggering_event, action, primary_state_change_event_id)
        for action in automation.actions
    ]

    # Conditionally add in actions that fire on specific trigger states
    if TriggerState.Triggered in firing.trigger_states:
        triggered_event = state_change_events[TriggerState.Triggered]
        source_actions += [
            (triggered_event, action, triggered_event.id)
            for action in automation.actions_on_trigger
        ]

    if TriggerState.Resolved in firing.trigger_states:
        resolved_event = state_change_events[TriggerState.Resolved]
        source_actions += [
            (resolved_event, action, resolved_event.id)
            for action in automation.actions_on_resolve
        ]

    trigger_id = completing_trigger_id or _idempotency_trigger_id(firing)
    occurrence = 0
    if is_reactive and firing.triggering_event is not None:
        counts = _reactive_firing_counts.get()
        if counts is not None:
            trigger_states = ",".join(sorted(s.value for s in firing.trigger_states))
            key = (automation.id, trigger_id, trigger_states)
            occurrence = counts[key]
            counts[key] = occurrence + 1

    actions = [
        TriggeredAction(
            id=_triggered_action_id(
                firing,
                index,
                trigger_id=trigger_id,
                occurrence=occurrence,
                is_reactive=is_reactive,
            ),
            automation=automation,
            firing=firing,
            triggered=firing.triggered,
            triggering_labels=firing.triggering_labels,
            triggering_event=action_triggering_event,
            action=action,
            action_index=index,
            automation_triggered_event_id=automation_triggered_event_id,
        )
        for index, (
            action_triggering_event,
            action,
            automation_triggered_event_id,
        ) in enumerate(source_actions)
    ]

    async with messaging.create_actions_publisher() as publisher:
        for action in actions:
            await publisher.publish_data(action.model_dump_json().encode(), {})


__events_clock_lock: Optional[asyncio.Lock] = None
_events_clock: Optional[float] = None
_events_clock_updated: Optional[float] = None
_events_clock_reset: Optional[float] = None
_events_clock_paused: bool = False


def _events_clock_lock() -> asyncio.Lock:
    global __events_clock_lock
    if __events_clock_lock is None:
        __events_clock_lock = asyncio.Lock()
    return __events_clock_lock


async def update_events_clock(event: ReceivedEvent) -> None:
    global _events_clock, _events_clock_updated
    async with _events_clock_lock():
        # An in-flight handler can finish after the consumer has stopped polling.
        if _events_clock_paused:
            return

        # we want the offset to be negative to represent that we are always
        # processing events behind realtime...
        now = prefect.types._datetime.now("UTC").timestamp()
        event_timestamp = event.occurred.timestamp()
        offset = event_timestamp - now

        # ...and we should clamp this value to zero so we don't inadvertently look like
        # we are processing the future
        if offset > 0.0:
            event_timestamp = now

        if not _events_clock or event_timestamp >= _events_clock:
            _events_clock = event_timestamp

        _events_clock_updated = now


async def get_events_clock() -> Optional[float]:
    global _events_clock
    return _events_clock


async def get_events_clock_offset() -> float:
    """Calculate the current clock offset.  This takes into account both the `occurred`
    of the last event, as well as the time we _saw_ the last event.  This helps to
    ensure that in low volume environments, we don't end up getting huge offsets."""
    global _events_clock, _events_clock_updated

    async with _events_clock_lock():
        if _events_clock is None or _events_clock_updated is None:
            return 0.0

        return _events_clock - _events_clock_updated


async def get_known_events_clock_offset(
    now: prefect.types._datetime.DateTime,
) -> Optional[float]:
    """The current clock offset, or `None` if the events clock can't be trusted as of
    `now`.  Until this process has handled an event, it can't tell how far behind the
    event stream it is, so the clock is only trusted once the process has been idle
    long enough to assume that it is caught up.  The offset is read under the same
    lock as the check, so a concurrent reset can't swap in an unknown clock's offset."""
    global _events_clock_reset

    async with _events_clock_lock():
        if _events_clock is not None and _events_clock_updated is not None:
            return _events_clock - _events_clock_updated

        # A consumer that isn't polling yet can't tell whether the stream is idle
        if _events_clock_paused:
            return None

        # A new process starts idling when it first needs the clock rather than at
        # import, since server startup can take a while before any events are consumed
        if _events_clock_reset is None:
            _events_clock_reset = now.timestamp()

        idle = now.timestamp() - _events_clock_reset
        if idle >= EVENTS_CLOCK_IDLE_THRESHOLD.total_seconds():
            return 0.0

        return None


async def reset_events_clock(paused: bool = False) -> None:
    """Forget the events clock.  If `paused`, the clock stays unknown until it is reset
    again, otherwise the idle timer starts now."""
    global _events_clock, _events_clock_updated, _events_clock_reset
    global _events_clock_paused
    async with _events_clock_lock():
        _events_clock = None
        _events_clock_updated = None
        _events_clock_paused = paused
        _events_clock_reset = (
            None if paused else prefect.types._datetime.now("UTC").timestamp()
        )


async def reactive_evaluation(event: ReceivedEvent, depth: int = 0) -> None:
    """
    Evaluate all automations that may apply to this event.

    Args:
    event (ReceivedEvent): The event to evaluate. This object contains all the necessary information
        about the event, including its type, associated resources, and metadata.
    depth (int, optional): The current recursion depth. This is used to prevent infinite recursion
        due to cyclic event dependencies. Defaults to 0 and is incremented with
        each recursive call.

    """
    async with AsyncExitStack() as stack:
        await update_events_clock(event)
        await stack.enter_async_context(
            get_triggers_causal_ordering().preceding_event_confirmed(
                reactive_evaluation, event, depth
            )
        )

        interested_triggers = find_interested_triggers(event)
        if not interested_triggers:
            return

        token = _reactive_firing_counts.set(defaultdict(int))
        try:
            for trigger in interested_triggers:
                logger.info(
                    "Automation %s, trigger %s covers event %r (%s) for %r at %r",
                    trigger.automation.id,
                    trigger.id,
                    event.event,
                    event.id,
                    event.resource.id,
                    event.occurred.isoformat(),
                )

                bucketing_key = trigger.bucketing_key(event)

                # `with_for_update=True` makes SQLite start with `BEGIN IMMEDIATE` so the
                # write lock is held before the bucket is read; a deferred transaction
                # that reads first cannot be upgraded to a write if another connection
                # commits in between and fails immediately with "database is locked".
                async with automations_session(
                    begin_transaction=True, with_for_update=True
                ) as session:
                    bucket: Optional["ORMAutomationBucket"] = None

                    if automation_held_events.holds_expect_events(trigger):
                        await automation_held_events.acquire_bucketing_key_lock(
                            session, trigger, bucketing_key
                        )

                    if trigger.after and trigger.starts_after(event.event):
                        # When an event matches both the after and expect, each event
                        # can both start a new bucket and increment the bucket that was
                        # started by the previous event.  Here we offset the bucket to
                        # start at -1 so that the first event will leave the bucket at 0
                        # after evaluation.  See the tests:
                        #
                        #   test_same_event_in_expect_and_after_never_reacts_immediately
                        #   test_same_event_in_expect_and_after_reacts_after_threshold_is_met
                        #   test_same_event_in_expect_and_after_proactively_does_not_fire
                        #   test_same_event_in_expect_and_after_proactively_fires
                        #
                        # in test_triggers_regressions.py for examples of how we expect
                        # this to behave.
                        #
                        # https://github.com/PrefectHQ/nebula/issues/4201
                        initial_count = -1 if trigger.expects(event.event) else 0
                        bucket = await ensure_bucket(
                            session,
                            trigger,
                            bucketing_key,
                            start=event.occurred,
                            end=event.occurred + trigger.within,
                            last_event=event,
                            initial_count=initial_count,
                        )

                    if (
                        not bucket
                        and not trigger.after
                        and trigger.expects(event.event)
                    ):
                        # When ensuring a bucket and _creating it for the first time_,
                        # use an old time so that we can catch any other events flowing
                        # through the system at the same time even if they are out of
                        # order.  After the trigger fires and creates its next bucket,
                        # time will start from that point forward.  We'll use our
                        # preceding event lookback variable as the horizon that we'll
                        # accept these older events.
                        #
                        # https://github.com/PrefectHQ/nebula/issues/7230
                        start = event.occurred - PRECEDING_EVENT_LOOKBACK

                        bucket = await ensure_bucket(
                            session,
                            trigger,
                            bucketing_key=bucketing_key,
                            start=start,
                            end=event.occurred + trigger.within,
                            last_event=event,
                        )

                    if not trigger.expects(event.event):
                        continue

                    if not bucket:
                        if automation_held_events.holds_expect_events(trigger):
                            # Only an `expect`-only event reaches this point.  It
                            # is held for any bucket that opens later over it.
                            bucket = await hold_expect_event(
                                session, trigger, bucketing_key, event
                            )
                        else:
                            bucket = await read_bucket(session, trigger, bucketing_key)
                        if not bucket:
                            continue

                    await evaluate(
                        session,
                        trigger,
                        bucket,
                        event.occurred,
                        triggering_event=event,
                    )
        finally:
            _reactive_firing_counts.reset(token)


# retry on operational errors to account for db flakiness with sqlite
@retry_async_fn(max_attempts=3, retry_on_exceptions=(sa.exc.OperationalError,))
async def get_lost_followers() -> List[ReceivedEvent]:
    """Get followers that have been sitting around longer than our lookback"""
    return await get_triggers_causal_ordering().get_lost_followers()


async def periodic_evaluation(now: prefect.types._datetime.DateTime) -> None:
    """Periodic tasks that should be run regularly, but not as often as every event"""
    # Keep the clock at entry as an upper bound on how far this pass can sweep.
    offset = await get_known_events_clock_offset(now)

    logger.debug("Running periodic evaluation at %s (offset %ss)", now, offset)

    # Held events are bounded only by this sweep, so a failure in the steps below
    # must not skip it.
    try:
        async with automations_session() as session:
            await automation_held_events.sweep_held_events(session, now)
            await session.commit()
    except Exception:
        logger.exception("Error sweeping held events")

    await reconcile_automations()

    # Any followers that have been sitting around longer than our lookback are never
    # going to see their leader event (maybe it was lost or took too long to arrive).
    # These events can just be evaluated now in the order they occurred.
    for event in await get_lost_followers():
        await reactive_evaluation(event)

    # A lost follower can reveal a backlog even after the idle timeout. Never
    # use the wall-time fallback to sweep buckets it just opened.
    current_offset = await get_known_events_clock_offset(now)
    if offset is None or current_offset is None:
        logger.debug("Skipping sweep of closed buckets until the events clock is known")
        return

    as_of = now + timedelta(seconds=min(offset, current_offset))
    buffer = PREFECT_EVENTS_EXPIRED_BUCKET_BUFFER.value()
    if _events_clock_reset is not None:
        elapsed = timedelta(seconds=now.timestamp() - _events_clock_reset)
        interval = get_current_settings().server.events.proactive_granularity
        # A trigger gets its next run only after evaluation succeeds. Protect
        # recent buckets while the first evaluation is pending, allowing for a
        # missed tick. Bound the wait because Docket may run on another worker.
        grace = max(buffer, 2 * interval)
        if elapsed <= EVENTS_CLOCK_IDLE_THRESHOLD + grace and any(
            trigger.posture == Posture.Proactive
            and trigger.id not in next_proactive_runs
            for trigger in triggers.values()
        ):
            as_of = min(as_of, now - elapsed)

    async with automations_session() as session:
        await sweep_closed_buckets(session, as_of - buffer)
        await session.commit()


async def evaluate_periodically(periodic_granularity: timedelta) -> None:
    """Runs periodic evaluation on the given interval"""
    logger.debug(
        "Starting periodic evaluation task every %s seconds",
        periodic_granularity.total_seconds(),
    )
    while True:
        try:
            await periodic_evaluation(prefect.types._datetime.now("UTC"))
        except Exception:
            logger.exception("Error running periodic evaluation")
        finally:
            await asyncio.sleep(periodic_granularity.total_seconds())


# The currently loaded automations for this shard, organized both by ID and by
# account and workspace
automations_by_id: Dict[UUID, Automation] = {}
triggers: Dict[TriggerID, EventTrigger] = {}
# Event pattern -> exact related name -> trigger IDs; None is the fallback.
# covers() checks all conditions after candidate selection.
_triggers_by_expect: dict[str, dict[str | None, set[TriggerID]]] = {}
next_proactive_runs: Dict[TriggerID, prefect.types._datetime.DateTime] = {}
automation_state_snapshot: Optional[AutomationStateSnapshot] = None

# This lock governs any changes to the set of loaded automations; any routine that will
# add/remove automations must be holding this lock when it does so.  It's best to use
# the methods below to access the loaded set of automations.
__automations_lock: Optional[asyncio.Lock] = None


def _automations_lock() -> asyncio.Lock:
    global __automations_lock
    if __automations_lock is None:
        __automations_lock = asyncio.Lock()
    return __automations_lock


def find_interested_triggers(event: ReceivedEvent) -> Collection[EventTrigger]:
    related_names: set[str | None] = {None}
    related_names.update(
        resource.get("prefect.resource.name") for resource in event.related
    )
    candidate_ids: set[TriggerID] = set()
    for expect_pattern, name_buckets in _triggers_by_expect.items():
        if fnmatch.fnmatchcase(event.event, expect_pattern):
            for name in related_names:
                candidate_ids.update(name_buckets.get(name, ()))
    candidates = [triggers[tid] for tid in candidate_ids if tid in triggers]
    return [trigger for trigger in candidates if trigger.covers(event)]


def clear_loaded_automations() -> None:
    automations_by_id.clear()
    triggers.clear()
    _triggers_by_expect.clear()
    next_proactive_runs.clear()


def _index_keys_for(trigger: EventTrigger) -> set[str]:
    # An empty `expect` means "match any event" (event_pattern is `.+`), so the
    # trigger must be reachable for every event regardless of its `after` set.
    if not trigger.expect:
        return {"*"}
    return trigger.expect | trigger.after


def _index_related_names_for(trigger: EventTrigger) -> set[str | None]:
    """Use one required literal-name selector, or None for fallback matching."""
    specifications = trigger.match_related
    if not isinstance(specifications, list):
        specifications = [specifications]
    # All specifications are required; one all-literal selector is enough.
    for specification in specifications:
        names = specification.get("prefect.resource.name")
        if names and all(
            not name.startswith("!")
            and not any(character in name for character in "*?[")
            for name in names
        ):
            return set(names)
    return {None}


def _index_trigger(trigger: EventTrigger) -> None:
    related_names = _index_related_names_for(trigger)
    for key in _index_keys_for(trigger):
        name_buckets = _triggers_by_expect.setdefault(key, {})
        for name in related_names:
            name_buckets.setdefault(name, set()).add(trigger.id)


def _unindex_trigger(trigger: EventTrigger) -> None:
    related_names = _index_related_names_for(trigger)
    for key in _index_keys_for(trigger):
        name_buckets = _triggers_by_expect.get(key)
        if name_buckets is None:
            continue
        for name in related_names:
            trigger_ids = name_buckets.get(name)
            if trigger_ids is not None:
                trigger_ids.discard(trigger.id)
                if not trigger_ids:
                    del name_buckets[name]
        if not name_buckets:
            del _triggers_by_expect[key]


def load_automation(automation: Optional[Automation]) -> None:
    """Loads the given automation into memory so that it is available for evaluations"""
    if not automation:
        return

    event_triggers = automation.triggers_of_type(EventTrigger)

    if not automation.enabled or not event_triggers:
        forget_automation(automation.id)
        return

    automations_by_id[automation.id] = automation

    for trigger in event_triggers:
        triggers[trigger.id] = trigger
        next_proactive_runs.pop(trigger.id, None)
        _index_trigger(trigger)


def forget_automation(automation_id: UUID) -> None:
    """Unloads the given automation from memory"""
    if automation := automations_by_id.pop(automation_id, None):
        for trigger in automation.triggers():
            triggers.pop(trigger.id, None)
            next_proactive_runs.pop(trigger.id, None)
        for trigger in automation.triggers_of_type(EventTrigger):
            _unindex_trigger(trigger)


async def automation_changed(
    automation_id: UUID,
    event: Literal["automation__created", "automation__updated", "automation__deleted"],
) -> None:
    global automation_state_snapshot

    async with _automations_lock():
        if event == "automation__deleted":
            forget_automation(automation_id)

        async with automations_session() as session:
            if event in ("automation__created", "automation__updated"):
                automation = await read_automation(session, automation_id)

                # Swap the automation without awaiting so that concurrent
                # evaluations never see it missing while it is being re-read
                if event == "automation__updated":
                    forget_automation(automation_id)
                load_automation(automation)

            automation_state_snapshot = await read_automation_state_snapshot(session)


@db_injector
async def load_automations(db: PrefectDBInterface, session: AsyncSession):
    """Replaces the loaded automations with all automations from the database"""
    query = sa.select(db.Automation)

    logger.debug("Loading automations")

    result = await session.execute(query)
    automations = [
        Automation.model_validate(automation, from_attributes=True)
        for automation in result.scalars().all()
    ]

    # Swap the loaded automations without awaiting so that concurrent evaluations
    # see either the previous set of automations or the new one, never an empty or
    # partially loaded set
    previous_automations = automations_by_id.copy()
    previous_triggers = triggers.copy()
    # Reload clears the outer index, leaving saved buckets intact.
    previous_triggers_by_expect = _triggers_by_expect.copy()
    previous_next_proactive_runs = next_proactive_runs.copy()

    clear_loaded_automations()
    try:
        for automation in automations:
            load_automation(automation)
    except Exception:
        clear_loaded_automations()
        automations_by_id.update(previous_automations)
        triggers.update(previous_triggers)
        _triggers_by_expect.update(previous_triggers_by_expect)
        next_proactive_runs.update(previous_next_proactive_runs)
        raise

    logger.debug(
        "Loaded %s automations with %s triggers", len(automations_by_id), len(triggers)
    )


@db_injector
async def read_automation_state_snapshot(
    db: PrefectDBInterface, session: AsyncSession
) -> AutomationStateSnapshot:
    query = sa.select(
        sa.func.max(db.Automation.updated),
        sa.func.count(db.Automation.id),
    ).select_from(db.Automation)

    latest_updated, count = (await session.execute(query)).one()

    return (
        prefect.types._datetime.create_datetime_instance(latest_updated)
        if latest_updated
        else None,
        count or 0,
    )


async def reconcile_automations(force: bool = False) -> bool:
    global automation_state_snapshot

    async with _automations_lock():
        async with automations_session() as session:
            current_snapshot = await read_automation_state_snapshot(session)
            if not force and current_snapshot == automation_state_snapshot:
                return False

            await load_automations(session)

            automation_state_snapshot = current_snapshot
            return True


@db_injector
async def remove_buckets_exceeding_threshold(
    db: PrefectDBInterface, session: AsyncSession, trigger: EventTrigger
):
    """Deletes bucket where the count has already exceeded the threshold"""
    assert isinstance(trigger, EventTrigger), repr(trigger)
    await session.execute(
        sa.delete(db.AutomationBucket).where(
            db.AutomationBucket.automation_id == trigger.automation.id,
            db.AutomationBucket.trigger_id == trigger.id,
            db.AutomationBucket.count >= trigger.threshold,
        )
    )


@db_injector
async def read_buckets_for_automation(
    db: PrefectDBInterface,
    session: AsyncSession,
    trigger: Trigger,
    batch_size: int = AUTOMATION_BUCKET_BATCH_SIZE,
) -> AsyncGenerator["ORMAutomationBucket", None]:
    """Yields buckets for the given automation and trigger in batches."""
    offset = 0

    while True:
        query = (
            sa.select(db.AutomationBucket)
            .where(
                db.AutomationBucket.automation_id == trigger.automation.id,
                db.AutomationBucket.trigger_id == trigger.id,
            )
            .order_by(db.AutomationBucket.start)
            .limit(batch_size)
            .offset(offset)
        )

        result = await session.execute(query)
        buckets = result.scalars().all()

        if not buckets:
            break

        for bucket in buckets:
            yield bucket

        offset += batch_size


@db_injector
async def read_bucket(
    db: PrefectDBInterface,
    session: AsyncSession,
    trigger: Trigger,
    bucketing_key: Tuple[str, ...],
) -> Optional["ORMAutomationBucket"]:
    """Gets the bucket this event would fall into for the given Automation, if there is
    one currently"""
    return await read_bucket_by_trigger_id(
        session,
        trigger.automation.id,
        trigger.id,
        bucketing_key,
    )


@db_injector
async def read_bucket_by_trigger_id(
    db: PrefectDBInterface,
    session: AsyncSession,
    automation_id: UUID,
    trigger_id: UUID,
    bucketing_key: Tuple[str, ...],
) -> "ORMAutomationBucket | None":
    """Gets the bucket this event would fall into for the given Automation, if there is
    one currently"""
    query = (
        sa.select(db.AutomationBucket)
        .where(
            db.AutomationBucket.automation_id == automation_id,
            db.AutomationBucket.trigger_id == trigger_id,
            db.AutomationBucket.bucketing_key == bucketing_key,
        )
        .execution_options(populate_existing=True)
    )
    result = await session.execute(query)
    return result.scalars().first()


async def hold_expect_event(
    session: AsyncSession,
    trigger: EventTrigger,
    bucketing_key: Tuple[str, ...],
    event: ReceivedEvent,
) -> "ORMAutomationBucket | None":
    """Holds the event for every bucket that opens later over it, and returns this
    key's current bucket for the caller to evaluate the event against.  Returns None
    when the caller has nothing to evaluate: no bucket exists, or an earlier
    evaluation of the same event held it."""
    # A held event was already counted by the bucket it was evaluated against or by
    # a bucket that opened over it, so evaluating it again would count it twice.
    if await automation_held_events.is_held(session, trigger, bucketing_key, event):
        return None

    # A bucket that opens later counts the held events in its window, and a bucket
    # that exists now counts this event only through the caller's evaluation, so
    # no bucket counts it twice.
    await automation_held_events.hold_event(session, trigger, bucketing_key, event)
    return await read_bucket(session, trigger, bucketing_key)


@db_injector
async def increment_bucket(
    db: PrefectDBInterface,
    session: AsyncSession,
    bucket: "ORMAutomationBucket",
    count: int,
    last_event: Optional[ReceivedEvent],
) -> "ORMAutomationBucket":
    """Adds the given count to the bucket, returning the new bucket"""
    additional_updates: dict[str, ReceivedEvent] = (
        {"last_event": last_event} if last_event else {}
    )
    await session.execute(
        db.queries.insert(db.AutomationBucket)
        .values(
            automation_id=bucket.automation_id,
            trigger_id=bucket.trigger_id,
            bucketing_key=bucket.bucketing_key,
            start=bucket.start,
            end=bucket.end,
            count=count,
            last_operation="increment_bucket[insert]",
        )
        .on_conflict_do_update(
            index_elements=[
                db.AutomationBucket.automation_id,
                db.AutomationBucket.trigger_id,
                db.AutomationBucket.bucketing_key,
            ],
            set_=dict(
                count=db.AutomationBucket.count + count,
                last_operation="increment_bucket[update]",
                updated=prefect.types._datetime.now("UTC"),
                **additional_updates,
            ),
        )
    )

    read_bucket = await read_bucket_by_trigger_id(
        session,
        bucket.automation_id,
        bucket.trigger_id,
        tuple(bucket.bucketing_key),
    )

    if TYPE_CHECKING:
        assert read_bucket is not None

    return read_bucket


@db_injector
async def start_new_bucket(
    db: PrefectDBInterface,
    session: AsyncSession,
    trigger: EventTrigger,
    bucketing_key: Tuple[str, ...],
    start: prefect.types._datetime.DateTime,
    end: prefect.types._datetime.DateTime,
    count: int,
    triggered_at: Optional[prefect.types._datetime.DateTime] = None,
    last_event: Optional[ReceivedEvent] = None,
) -> "ORMAutomationBucket":
    """Ensures that a bucket with the given start and end exists with the given count
    plus any held `expect` events that occurred inside its window, returning the new
    bucket"""
    automation = trigger.automation

    # The held events are counted inside the upsert rather than in a query of their
    # own, because this runs on every window roll of a heartbeat-style trigger.
    new_count: int | sa.ColumnElement[int] = count
    if automation_held_events.holds_expect_events(trigger):
        new_count = count + automation_held_events.held_events_in_window(
            trigger, bucketing_key, start, end
        )

    await session.execute(
        db.queries.insert(db.AutomationBucket)
        .values(
            automation_id=automation.id,
            trigger_id=trigger.id,
            bucketing_key=bucketing_key,
            start=start,
            end=end,
            count=new_count,
            last_operation="start_new_bucket[insert]",
            triggered_at=triggered_at,
            last_event=last_event,
        )
        .on_conflict_do_update(
            index_elements=[
                db.AutomationBucket.automation_id,
                db.AutomationBucket.trigger_id,
                db.AutomationBucket.bucketing_key,
            ],
            set_=dict(
                start=start,
                end=end,
                count=new_count,
                last_operation="start_new_bucket[update]",
                updated=prefect.types._datetime.now("UTC"),
                triggered_at=triggered_at,
                last_event=last_event,
            ),
        )
    )

    read_bucket = await read_bucket_by_trigger_id(
        session,
        automation.id,
        trigger.id,
        tuple(bucketing_key),
    )

    if TYPE_CHECKING:
        assert read_bucket is not None

    return read_bucket


@db_injector
async def ensure_bucket(
    db: PrefectDBInterface,
    session: AsyncSession,
    trigger: EventTrigger,
    bucketing_key: Tuple[str, ...],
    start: prefect.types._datetime.DateTime,
    end: prefect.types._datetime.DateTime,
    last_event: Optional[ReceivedEvent],
    initial_count: int = 0,
) -> "ORMAutomationBucket":
    """Ensures that a bucket has been started for the given automation and key,
    returning the current bucket.  Will not modify the existing bucket.  A new bucket
    starts at `initial_count` plus any held `expect` events that occurred inside its
    window."""
    automation = trigger.automation

    # The held events are counted inside the upsert rather than in a query of their
    # own, because this runs on every `after` event, and the count only matters when
    # the bucket is new.
    new_count: int | sa.ColumnElement[int] = initial_count
    if automation_held_events.holds_expect_events(trigger):
        new_count = initial_count + automation_held_events.held_events_in_window(
            trigger, bucketing_key, start, end
        )

    await session.execute(
        db.queries.insert(db.AutomationBucket)
        .values(
            automation_id=automation.id,
            trigger_id=trigger.id,
            bucketing_key=bucketing_key,
            last_event=last_event,
            start=start,
            end=end,
            count=new_count,
            last_operation="ensure_bucket[insert]",
        )
        .on_conflict_do_update(
            index_elements=[
                db.AutomationBucket.automation_id,
                db.AutomationBucket.trigger_id,
                db.AutomationBucket.bucketing_key,
            ],
            set_=dict(
                # no-op, but this counts as an update so the query returns a row.
                # The existing last_event stays, because evaluation may keep an
                # `expect`-only event that counted in this bucket as the firing
                # context of the next window.
                count=db.AutomationBucket.count,
            ),
        )
    )

    read_bucket = await read_bucket_by_trigger_id(
        session, automation.id, trigger.id, tuple(bucketing_key)
    )

    if TYPE_CHECKING:
        assert read_bucket is not None

    return read_bucket


@db_injector
async def remove_bucket(
    db: PrefectDBInterface, session: AsyncSession, bucket: "ORMAutomationBucket"
):
    """Removes the given bucket from the database"""
    await session.execute(
        sa.delete(db.AutomationBucket).where(
            db.AutomationBucket.automation_id == bucket.automation_id,
            db.AutomationBucket.trigger_id == bucket.trigger_id,
            db.AutomationBucket.bucketing_key == bucket.bucketing_key,
        )
    )


@db_injector
async def sweep_closed_buckets(
    db: PrefectDBInterface,
    session: AsyncSession,
    older_than: prefect.types._datetime.DateTime,
) -> None:
    await session.execute(
        sa.delete(db.AutomationBucket).where(db.AutomationBucket.end <= older_than)
    )


async def reset() -> None:
    """Resets the in-memory state of the service"""
    global automation_state_snapshot

    await reset_events_clock()
    clear_loaded_automations()
    automation_state_snapshot = None


async def listen_for_automation_changes() -> None:
    """
    Listens for any changes to automations via PostgreSQL NOTIFY/LISTEN,
    and applies those changes to the set of loaded automations.
    """
    logger.info("Starting automation change listener")

    while True:
        conn = None
        try:
            conn = await get_pg_notify_connection()
            if not conn:
                logger.debug(
                    "PostgreSQL NOTIFY/LISTEN not available (not using PostgreSQL). "
                    "Automation changes will not be synchronized across servers."
                )
                return

            logger.info(
                f"Listening for automation changes on {AUTOMATION_CHANGES_CHANNEL}"
            )

            await reconcile_automations()

            async for payload in pg_listen(
                conn,
                AUTOMATION_CHANGES_CHANNEL,
                heartbeat_interval=get_current_settings().server.services.triggers.pg_notify_heartbeat_interval_seconds,
            ):
                try:
                    data = from_json(payload)
                    automation_id = UUID(data["automation_id"])
                    event_type = data["event_type"]

                    logger.info(
                        f"Received automation change notification: {event_type} for {automation_id}"
                    )

                    event_map: dict[str, AutomationChangeEvent] = {
                        "created": "automation__created",
                        "updated": "automation__updated",
                        "deleted": "automation__deleted",
                    }

                    if event_type in event_map:
                        await automation_changed(automation_id, event_map[event_type])
                    else:
                        logger.warning(f"Unknown automation event type: {event_type}")

                except Exception as e:
                    logger.error(
                        f"Error processing automation change notification: {e}",
                        exc_info=True,
                    )

        except asyncio.CancelledError:
            logger.info("Automation change listener cancelled")
            break
        except Exception as e:
            reconnect_seconds = get_current_settings().server.services.triggers.pg_notify_reconnect_interval_seconds
            logger.error(
                f"Error in automation change listener: {e}. Reconnecting in {reconnect_seconds}s...",
                exc_info=True,
            )
            await asyncio.sleep(reconnect_seconds)
        finally:
            if conn and not conn.is_closed():
                await conn.close()


@asynccontextmanager
async def consumer(
    periodic_granularity: timedelta = timedelta(seconds=5),
) -> AsyncGenerator[MessageHandler, None]:
    """The `triggers.consumer` processes all Events arriving on the event bus to
    determine if they meet the automation criteria, queuing up a corresponding
    `TriggeredAction` for the `actions` service if the automation criteria is met."""
    # The clock only describes the stream while this consumer is handling it, and the
    # consumer may be starting behind the stream, so the clock is unknown until it
    # handles an event or has been polling an idle stream for a while
    await reset_events_clock(paused=True)

    # Start the automation change listener task
    sync_task = asyncio.create_task(listen_for_automation_changes())
    proactive_task: asyncio.Task[None] | None = None

    ordering = get_triggers_causal_ordering()

    async def message_handler(message: Message):
        if not message.data:
            logger.warning("Message had no data")

            return

        if not message.attributes:
            logger.warning("Message had no attributes")

            return

        if message.attributes.get("event") == "prefect.log.write":
            return

        try:
            event_id = UUID(message.attributes["id"])
        except (KeyError, ValueError, TypeError):
            logger.warning(
                "Unable to get event ID from message attributes: %s",
                repr(message.attributes),
            )
            return

        if await ordering.event_has_been_seen(event_id):
            return

        event = ReceivedEvent.model_validate_json(message.data)

        try:
            await reactive_evaluation(event)
        except EventArrivedEarly:
            pass  # it's fine to ACK this message, since it is safe in the DB

    try:
        await reconcile_automations(force=True)

        # Reconciling can be slow, so only start the idle timer once this consumer is
        # about to start handling events
        await reset_events_clock()

        proactive_task = asyncio.create_task(
            evaluate_periodically(periodic_granularity)
        )

        logger.debug("Starting reactive evaluation task")
        yield message_handler
    finally:
        # Docket can still evaluate proactive triggers while these tasks drain.
        await reset_events_clock(paused=True)
        background_tasks = [t for t in (sync_task, proactive_task) if t is not None]
        for task in background_tasks:
            task.cancel()
        # Wait for tasks to finish
        await asyncio.gather(*background_tasks, return_exceptions=True)


async def proactive_evaluation(
    trigger: EventTrigger,
    as_of: prefect.types._datetime.DateTime,
    offset: Optional[float] = None,
) -> prefect.types._datetime.DateTime:
    """The core proactive evaluation operation for a single Automation"""
    assert isinstance(trigger, EventTrigger), repr(trigger)
    automation = trigger.automation

    if offset is None:
        offset = await get_events_clock_offset()
    as_of += timedelta(seconds=offset)

    logger.debug(
        "Evaluating automation %s trigger %s proactively as of %s (offset %ss)",
        automation.id,
        trigger.id,
        as_of,
        offset,
    )

    # By default, the next run will come after the full trigger window, but it
    # may be sooner based on the state of the buckets
    run_again_at = as_of + trigger.within

    async with automations_session() as session:
        try:
            if not trigger.for_each:
                if automation_held_events.holds_expect_events(trigger):
                    await automation_held_events.acquire_bucketing_key_lock(
                        session, trigger, tuple()
                    )
                await ensure_bucket(
                    session,
                    trigger,
                    bucketing_key=tuple(),
                    start=as_of,
                    end=as_of + trigger.within,
                    last_event=None,
                )

            # preemptively delete buckets where possible without
            # evaluating them in memory
            await remove_buckets_exceeding_threshold(session, trigger)

            async for bucket in read_buckets_for_automation(session, trigger):
                next_bucket = await evaluate(
                    session, trigger, bucket, as_of, triggering_event=None
                )
                if next_bucket and as_of < next_bucket.end < run_again_at:
                    run_again_at = prefect.types._datetime.create_datetime_instance(
                        next_bucket.end
                    )

            return run_again_at
        finally:
            await session.commit()


async def evaluate_proactive_triggers() -> None:
    for trigger in list(triggers.values()):
        if trigger.posture != Posture.Proactive:
            continue

        now = prefect.types._datetime.now("UTC")
        if next_proactive_runs.get(trigger.id, now) > now:
            continue

        # The consumer can reset the clock while a previous trigger is evaluated.
        offset = await get_known_events_clock_offset(now)
        if offset is None:
            logger.debug(
                "Skipping proactive evaluation until the events clock is known"
            )
            return

        try:
            run_again_at = await proactive_evaluation(trigger, now, offset=offset)
            logger.debug(
                "Automation %s trigger %s will run again at %s",
                trigger.automation.id,
                trigger.id,
                run_again_at,
            )
            next_proactive_runs[trigger.id] = run_again_at
        except Exception:
            logger.exception(
                "Error evaluating automation %s trigger %s proactively",
                trigger.automation.id,
                trigger.id,
            )
