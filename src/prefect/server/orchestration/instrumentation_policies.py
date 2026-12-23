"""
Orchestration rules related to instrumenting the orchestration engine for Prefect
Observability
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Coroutine
from typing import Any

from sqlalchemy import event as sa_event
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Session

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

_PENDING_FLOW_RUN_STATE_EVENTS = "_pending_flow_run_state_events"

# Publications scheduled by commit hooks, kept so the server can wait for them
# during shutdown instead of cancelling them when the event services stop.
_PENDING_EVENT_PUBLICATIONS: set[asyncio.Task[None]] = set()


def run_coro_after_commit(coro: Coroutine[Any, Any, None]) -> None:
    """Run a coroutine scheduled from a SQLAlchemy after_commit listener.

    The listener runs synchronously inside `AsyncSession.commit()`. When
    commit is called on an event loop, schedule the work on that loop instead
    of blocking it with `run_coro_as_sync`; use the synchronous bridge only
    when no loop is running.
    """
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        run_coro_as_sync(coro)
    else:
        task = create_task(coro)
        _PENDING_EVENT_PUBLICATIONS.add(task)
        task.add_done_callback(_PENDING_EVENT_PUBLICATIONS.discard)


async def drain_after_commit_tasks() -> None:
    """Wait for coroutines scheduled by commit hooks to finish.

    The server awaits this during shutdown, before its event services stop, so
    committed state changes do not lose their events. Tests also await this to
    assert on events published after a commit.
    """
    loop = asyncio.get_running_loop()
    while True:
        tasks = [
            task
            for task in list(_PENDING_EVENT_PUBLICATIONS)
            if task.get_loop() is loop
        ]
        if not tasks:
            return
        _PENDING_EVENT_PUBLICATIONS.difference_update(tasks)
        await asyncio.gather(*tasks, return_exceptions=True)


def _emit_pending_flow_run_state_events(sync_session: Session) -> None:
    pending: list[Event] = sync_session.info.get(_PENDING_FLOW_RUN_STATE_EVENTS, [])
    if not pending:
        return

    to_emit = list(pending)
    pending.clear()

    async def emit() -> None:
        for event in to_emit:
            try:
                async with PrefectServerEventsClient() as events:
                    await events.emit(event)
            except Exception:
                logger.warning(
                    "Failed to emit flow run state change event for flow run %s "
                    "after commit",
                    event.resource.id,
                    exc_info=True,
                )

    # Emit after the transaction has committed, without blocking the event
    # loop that called AsyncSession.commit(). Each event is isolated so a
    # publish failure cannot fail the already-committed transaction or drop
    # the remaining events in the batch.
    run_coro_after_commit(emit())


def _discard_pending_flow_run_state_events(
    sync_session: Session, previous_transaction: Any
) -> None:
    sync_session.info.get(_PENDING_FLOW_RUN_STATE_EVENTS, []).clear()


def _queue_flow_run_state_event(session: AsyncSession, event: Event) -> None:
    sync_session = session.sync_session
    pending: list[Event] | None = sync_session.info.get(_PENDING_FLOW_RUN_STATE_EVENTS)
    if pending is None:
        pending = sync_session.info[_PENDING_FLOW_RUN_STATE_EVENTS] = []
        sa_event.listen(
            sync_session, "after_commit", _emit_pending_flow_run_state_events
        )
        sa_event.listen(
            sync_session, "after_soft_rollback", _discard_pending_flow_run_state_events
        )
    pending.append(event)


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

        state_change_event = await flow_run_state_change_event(
            session=context.session,
            occurred=validated_state.timestamp,
            flow_run=context.run,
            initial_state_id=initial_state.id if initial_state else None,
            initial_state=initial_state,
            validated_state_id=validated_state.id,
            validated_state=validated_state,
        )

        # The flow run is not visible to other sessions until this transaction
        # commits. Queue the event and publish it from the commit hook instead
        # of emitting it while the transaction is still open.
        _queue_flow_run_state_event(context.session, state_change_event)
