"""Benchmarks for `count_flow_runs` query construction and SQLite execution."""

from __future__ import annotations

import asyncio
import datetime
from contextlib import AsyncExitStack, closing
from pathlib import Path
from typing import TYPE_CHECKING, Any
from uuid import uuid4

import pytest
import sqlalchemy as sa

from prefect.server import models, schemas
from prefect.server.database.dependencies import (
    provide_database_interface,
    temporary_database_interface,
)
from prefect.settings import PREFECT_SERVER_DATABASE_CONNECTION_URL, temporary_settings

if TYPE_CHECKING:
    from pytest_benchmark.fixture import BenchmarkFixture

N_TOTAL = 1_000
N_MATCHING = 100


async def _setup_entities(session: Any) -> tuple[Any, ...]:
    target_flow = await models.flows.create_flow(
        session=session,
        flow=schemas.core.Flow(name=f"bench-flow-target-{uuid4()}"),
    )
    decoy_flow = await models.flows.create_flow(
        session=session,
        flow=schemas.core.Flow(name=f"bench-flow-decoy-{uuid4()}"),
    )
    target_dep = await models.deployments.create_deployment(
        session=session,
        deployment=schemas.core.Deployment(
            name=f"bench-dep-target-{uuid4()}", flow_id=target_flow.id
        ),
    )
    decoy_dep = await models.deployments.create_deployment(
        session=session,
        deployment=schemas.core.Deployment(
            name=f"bench-dep-decoy-{uuid4()}", flow_id=decoy_flow.id
        ),
    )
    target_wp = await models.workers.create_work_pool(
        session=session,
        work_pool=schemas.actions.WorkPoolCreate(name=f"bench-wp-target-{uuid4()}"),
    )
    decoy_wp = await models.workers.create_work_pool(
        session=session,
        work_pool=schemas.actions.WorkPoolCreate(name=f"bench-wp-decoy-{uuid4()}"),
    )
    target_wq = await models.workers.create_work_queue(
        session=session,
        work_pool_id=target_wp.id,
        work_queue=schemas.actions.WorkQueueCreate(name=f"bench-wq-target-{uuid4()}"),
    )
    decoy_wq = await models.workers.create_work_queue(
        session=session,
        work_pool_id=decoy_wp.id,
        work_queue=schemas.actions.WorkQueueCreate(name=f"bench-wq-decoy-{uuid4()}"),
    )
    await session.flush()
    return (
        target_flow.id,
        target_dep.id,
        target_wp.id,
        target_wq.id,
        decoy_flow.id,
        decoy_dep.id,
        decoy_wq.id,
    )


async def _seed(
    session: Any,
    db: Any,
    ids: tuple[Any, ...],
    n_total: int,
    n_matching: int,
) -> None:
    target_flow_id, target_dep_id, _, target_wq_id = ids[:4]
    decoy_flow_id, decoy_dep_id, decoy_wq_id = ids[4:]
    now = datetime.datetime(2024, 1, 1, tzinfo=datetime.UTC)
    base = {
        "created": now,
        "updated": now,
        "run_count": 0,
        "total_run_time": datetime.timedelta(0),
        "parameters": {},
        "tags": [],
        "context": {},
        "empirical_policy": {},
        "auto_scheduled": 0,
    }
    matching_rows = [
        {
            **base,
            "id": str(uuid4()),
            "name": f"run-match-{i}",
            "flow_id": str(target_flow_id),
            "deployment_id": str(target_dep_id),
            "work_queue_id": str(target_wq_id),
        }
        for i in range(n_matching)
    ]
    decoy_rows = [
        {
            **base,
            "id": str(uuid4()),
            "name": f"run-decoy-{i}",
            "flow_id": str(decoy_flow_id),
            "deployment_id": str(decoy_dep_id),
            "work_queue_id": str(decoy_wq_id),
        }
        for i in range(n_total - n_matching)
    ]
    all_rows = matching_rows + decoy_rows
    chunk = 500
    for start in range(0, len(all_rows), chunk):
        await session.execute(
            db.FlowRun.__table__.insert(), all_rows[start : start + chunk]
        )


@pytest.fixture(scope="module")
def count_flow_runs_env(tmp_path_factory: pytest.TempPathFactory):
    """Create and seed an isolated SQLite database once for this benchmark module."""
    db_path: Path = tmp_path_factory.mktemp("bench_count_flow_runs") / "bench.db"
    db_url = f"sqlite+aiosqlite:///{db_path}"

    async def setup(stack: AsyncExitStack):
        db = provide_database_interface()
        await db.create_db()
        engine = await db.engine()
        stack.push_async_callback(engine.dispose)
        async with engine.begin() as conn:
            for col in ("deployment_id", "work_queue_id", "flow_id"):
                await conn.execute(
                    sa.text(
                        f"CREATE INDEX IF NOT EXISTS ix_flow_run_{col} ON flow_run ({col})"
                    )
                )
        async with db.session_context(begin_transaction=True) as session:
            ids = await _setup_entities(session)
            await _seed(session, db, ids, N_TOTAL, N_MATCHING)

        session = await stack.enter_async_context(db.session_context())
        return session, ids

    with (
        temporary_settings(updates={PREFECT_SERVER_DATABASE_CONNECTION_URL: db_url}),
        temporary_database_interface(),
        closing(asyncio.new_event_loop()) as loop,
    ):
        stack = AsyncExitStack()
        try:
            session, ids = loop.run_until_complete(setup(stack))
            target_flow_id, target_dep_id, target_wp_id, target_wq_id = ids[:4]

            dep_f = schemas.filters.DeploymentFilter(
                id=schemas.filters.DeploymentFilterId(any_=[target_dep_id])
            )
            wq_f = schemas.filters.WorkQueueFilter(
                id=schemas.filters.WorkQueueFilterId(any_=[target_wq_id])
            )
            wp_f = schemas.filters.WorkPoolFilter(
                id=schemas.filters.WorkPoolFilterId(any_=[target_wp_id])
            )
            flow_f = schemas.filters.FlowFilter(
                id=schemas.filters.FlowFilterId(any_=[target_flow_id])
            )

            filters: dict[str, dict[str, Any]] = {
                "deployment": {"deployment_filter": dep_f},
                "work_queue": {"work_queue_filter": wq_f},
                "work_pool": {"work_pool_filter": wp_f},
                "flow": {"flow_filter": flow_f},
                "all_four": {
                    "deployment_filter": dep_f,
                    "work_queue_filter": wq_f,
                    "work_pool_filter": wp_f,
                    "flow_filter": flow_f,
                },
            }
            yield loop, session, filters
        finally:
            loop.run_until_complete(stack.aclose())


@pytest.mark.parametrize(
    "filter_name",
    ["deployment", "work_queue", "work_pool", "flow", "all_four"],
)
def bench_count_flow_runs(
    benchmark: BenchmarkFixture,
    count_flow_runs_env: tuple[
        asyncio.AbstractEventLoop, Any, dict[str, dict[str, Any]]
    ],
    filter_name: str,
) -> None:
    loop, session, filters = count_flow_runs_env
    kwargs = filters[filter_name]

    def run_query() -> int:
        return loop.run_until_complete(
            models.flow_runs.count_flow_runs(session=session, **kwargs)
        )

    count = benchmark(run_query)
    if count != N_MATCHING:
        raise RuntimeError(f"Expected {N_MATCHING} matching flow runs, got {count}")
