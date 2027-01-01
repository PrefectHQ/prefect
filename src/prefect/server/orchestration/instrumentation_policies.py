"""
Orchestration rules related to instrumenting the orchestration engine for Prefect
Observability
"""

from __future__ import annotations

import asyncio
import logging

from sqlalchemy import event
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Session, SessionTransaction

from prefect.logging import get_logger
from prefect.server.database import orm_models
from prefect.server.events.clients import PrefectServerEventsClient
from prefect.server.events.schemas.events import Event
from prefect.server.models.events import (
    TRUNCATE_STATE_MESSAGES_AT,
    flow_run_state_change_event,
    truncated_to,
)
from prefect.server.orchestration.rules import (
    FlowOrchestrationContext,
    FlowRunUniversalTransform,
    OrchestrationContext,
)
from prefect.server.schemas import core
from prefect.utilities.asyncutils import create_task, run_coro_as_sync

logger: logging.Logger = get_logger(__name__)

_PENDING_FLOW_RUN_STATE_EVENTS = "prefect_pending_flow_run_state_events"

# Publisher tasks scheduled from `after_commit` listeners, scoped by the
# event loop they were scheduled on. Tracked so graceful shutdown can drain
# them instead of dropping committed state events; scoping by loop keeps a
# drain on one loop from awaiting tasks owned by another (possibly closed)
# loop.
_pending_publisher_tasks: dict[asyncio.AbstractEventLoop, set[asyncio.Task[None]]] = {}


async def drain_pending_flow_run_state_events() -> None:
    """Wait for deferred flow run state event publishers on this loop."""
    loop = asyncio.get_running_loop()
    tasks = _pending_publisher_tasks.get(loop)
    while tasks:
        await asyncio.gather(*list(tasks), return_exceptions=True)
        # Discard finished publishers here as well as in their done
        # callbacks, so the loop cannot spin on a completed task whose
        # callback has not run yet. New publishers registered while
        # gathering remain in the set and are drained by the next pass.
        tasks.difference_update([task for task in tasks if task.done()])
    _pending_publisher_tasks.pop(loop, None)


def _emit_pending_flow_run_state_events(sync_session: Session) -> None:
    pending: list[Event] = sync_session.info.get(_PENDING_FLOW_RUN_STATE_EVENTS, [])
    if not pending:
        return
    events = list(pending)
    pending.clear()

    async def emit() -> None:
        # Cover the whole client context: some clients (e.g. Redis) buffer
        # events and only flush on exit, so a failure there would otherwise
        # drop every buffered event without a warning.
        try:
            async with PrefectServerEventsClient() as client:
                for index, state_event in enumerate(events):
                    try:
                        await client.emit(state_event)
                    except Exception:
                        # Buffering clients (e.g. Redis) also flush when
                        # their batch fills, so a failure here can drop
                        # earlier events from this batch that were only
                        # buffered, not yet written. Name them all.
                        logger.warning(
                            "Failed to emit flow run state event %s (%s) "
                            "after commit; affected event IDs: %s",
                            state_event.event,
                            state_event.id,
                            [str(event.id) for event in events[: index + 1]],
                            exc_info=True,
                        )
        except Exception:
            logger.warning(
                "Failed to emit flow run state events after commit; "
                "affected event IDs: %s",
                [str(state_event.id) for state_event in events],
                exc_info=True,
            )

    # This listener runs inside `session.commit()`, so emission is
    # scheduled on the running loop rather than awaited here.
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        run_coro_as_sync(emit())
    else:
        task = create_task(emit())
        tasks = _pending_publisher_tasks.setdefault(loop, set())
        tasks.add(task)

        def _discard(done: asyncio.Task[None], _tasks: set = tasks) -> None:
            _tasks.discard(done)

        task.add_done_callback(_discard)


def _discard_pending_flow_run_state_events(
    sync_session: Session, previous_transaction: SessionTransaction
) -> None:
    pending: list[Event] = sync_session.info.get(_PENDING_FLOW_RUN_STATE_EVENTS, [])
    pending.clear()


class InstrumentFlowRunStateTransitions(FlowRunUniversalTransform):
    """When a Flow Run changes states, fire a Prefect Event for the state change"""

    async def after_transition(
        self, context: OrchestrationContext[orm_models.FlowRun, core.FlowRunPolicy]
    ) -> None:
        if not context.proposed_state or not context.validated_state:
            return

        if not isinstance(context, FlowOrchestrationContext):
            return

        initial_state = (
            context.initial_state.model_copy() if context.initial_state else None
        )
        validated_state = context.validated_state.model_copy()

        # Guard against passing large state payloads to arq
        if initial_state and context.initial_state:
            initial_state.timestamp = context.initial_state.timestamp
            initial_state.message = truncated_to(
                TRUNCATE_STATE_MESSAGES_AT, initial_state.message
            )
        if validated_state:
            validated_state.timestamp = context.validated_state.timestamp
            validated_state.message = truncated_to(
                TRUNCATE_STATE_MESSAGES_AT, validated_state.message
            )

        assert isinstance(context.session, AsyncSession)

        # Build the event now, while the session can still read related
        # resources, but only emit it once the transaction that wrote the
        # state commits. Emitting inside the transaction lets automations
        # triggered by the event read a flow run that does not exist yet
        # (widest with bulk creation, where every run shares one commit).
        state_event = await flow_run_state_change_event(
            session=context.session,
            occurred=validated_state.timestamp,
            flow_run=context.run,
            initial_state_id=initial_state.id if initial_state else None,
            initial_state=initial_state,
            validated_state_id=validated_state.id,
            validated_state=validated_state,
        )

        sync_session = context.session.sync_session
        pending: list[Event] | None = sync_session.info.get(
            _PENDING_FLOW_RUN_STATE_EVENTS
        )
        if pending is None:
            pending = sync_session.info[_PENDING_FLOW_RUN_STATE_EVENTS] = []
            event.listen(
                sync_session, "after_commit", _emit_pending_flow_run_state_events
            )
            event.listen(
                sync_session,
                "after_soft_rollback",
                _discard_pending_flow_run_state_events,
            )
        pending.append(state_event)
