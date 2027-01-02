"""
Tests for the ValidateDeploymentConcurrencyAtRunning orchestration rule.
"""

import asyncio
import contextlib
import datetime
from uuid import UUID, uuid4

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from prefect.server import models, schemas
from prefect.server.concurrency.lease_storage import (
    ConcurrencyLeaseHolder,
    ConcurrencyLimitLeaseMetadata,
    get_concurrency_lease_storage,
)
from prefect.server.database import (
    PrefectDBInterface,
    orm_models,
    provide_database_interface,
)
from prefect.server.orchestration.core_policy import (
    CoreFlowPolicy,
    ValidateDeploymentConcurrencyAtRunning,
)
from prefect.server.schemas import states
from prefect.server.schemas.core import ConcurrencyLimitStrategy
from prefect.server.schemas.responses import SetStateStatus
from prefect.server.services.repossessor import revoke_expired_lease

pytestmark = pytest.mark.clear_db


class ExpectedDeploymentConcurrencyReleaseRace(AssertionError):
    """A known release race consumed another lease's capacity."""


class ExpectedDeploymentConcurrencyReacquisitionLeak(AssertionError):
    """A nullified transition left reacquired capacity without durable ownership."""


class TestValidateDeploymentConcurrencyAtRunning:
    """Tests for ValidateDeploymentConcurrencyAtRunning orchestration rule."""

    async def create_deployment_with_concurrency_limit(
        self,
        session: AsyncSession,
        limit: int,
        flow: orm_models.Flow,
        grace_period: int = 600,
        collision_strategy: ConcurrencyLimitStrategy = ConcurrencyLimitStrategy.CANCEL_NEW,
    ) -> orm_models.Deployment:
        """Helper to create a deployment with a concurrency limit."""
        deployment_schema = schemas.core.Deployment(
            name=f"test-deployment-{uuid4()}",
            flow_id=flow.id,
            concurrency_limit=limit,
            concurrency_options={
                "collision_strategy": collision_strategy.value,
                "grace_period_seconds": grace_period,
            },
        )

        deployment = await models.deployments.create_deployment(
            session=session,
            deployment=deployment_schema,
        )
        await session.flush()
        return deployment

    async def test_copies_lease_id_when_no_validation_needed(
        self,
        session: AsyncSession,
        initialize_orchestration,
        flow: orm_models.Flow,
    ):
        """Test that lease ID is copied when there's no lease to validate."""
        deployment = await self.create_deployment_with_concurrency_limit(
            session, 1, flow
        )
        running_transition = (states.StateType.PENDING, states.StateType.RUNNING)

        # Create a flow run context without a lease
        ctx = await initialize_orchestration(
            session,
            "flow",
            *running_transition,
            deployment_id=deployment.id,
            initial_details={},  # No lease ID
        )

        async with contextlib.AsyncExitStack() as stack:
            ctx = await stack.enter_async_context(
                ValidateDeploymentConcurrencyAtRunning(ctx, *running_transition)
            )
            await ctx.validate_proposed_state()

        assert ctx.response_status == SetStateStatus.ACCEPT
        assert ctx.proposed_state is not None
        assert ctx.proposed_state.state_details.deployment_concurrency_lease_id is None

    async def test_renews_lease_when_valid(
        self,
        session: AsyncSession,
        initialize_orchestration,
        flow: orm_models.Flow,
    ):
        """Test that a valid lease is renewed successfully."""
        deployment = await self.create_deployment_with_concurrency_limit(
            session, 1, flow, grace_period=60
        )
        running_transition = (states.StateType.PENDING, states.StateType.RUNNING)

        # Create a lease
        assert deployment.concurrency_limit_id is not None
        lease_storage = get_concurrency_lease_storage()
        lease = await lease_storage.create_lease(
            resource_ids=[deployment.concurrency_limit_id],
            ttl=datetime.timedelta(seconds=60),
            metadata=ConcurrencyLimitLeaseMetadata(
                slots=1,
                holder=ConcurrencyLeaseHolder(type="flow_run", id=str(uuid4())),
            ),
        )

        ctx = await initialize_orchestration(
            session,
            "flow",
            *running_transition,
            deployment_id=deployment.id,
            initial_details={"deployment_concurrency_lease_id": str(lease.id)},
            client_version="3.5.0",
        )

        async with contextlib.AsyncExitStack() as stack:
            ctx = await stack.enter_async_context(
                ValidateDeploymentConcurrencyAtRunning(ctx, *running_transition)
            )
            await ctx.validate_proposed_state()

        assert ctx.response_status == SetStateStatus.ACCEPT
        assert ctx.proposed_state is not None
        assert (
            ctx.proposed_state.state_details.deployment_concurrency_lease_id == lease.id
        )

    async def test_reacquires_slot_after_lease_expiry(
        self,
        session: AsyncSession,
        initialize_orchestration,
        flow: orm_models.Flow,
    ):
        """Test that a slot is re-acquired when lease has expired."""
        deployment = await self.create_deployment_with_concurrency_limit(
            session, 1, flow
        )
        running_transition = (states.StateType.PENDING, states.StateType.RUNNING)

        # Create a lease and immediately expire it by revoking
        assert deployment.concurrency_limit_id is not None
        lease_storage = get_concurrency_lease_storage()
        lease = await lease_storage.create_lease(
            resource_ids=[deployment.concurrency_limit_id],
            ttl=datetime.timedelta(seconds=60),
            metadata=ConcurrencyLimitLeaseMetadata(
                slots=1,
                holder=ConcurrencyLeaseHolder(type="flow_run", id=str(uuid4())),
            ),
        )

        # Revoke the lease to simulate expiry
        await lease_storage.revoke_lease(lease.id)

        # Decrement the active slots to simulate the lease reaper cleanup
        await models.concurrency_limits_v2.bulk_decrement_active_slots(
            session=session,
            concurrency_limit_ids=[deployment.concurrency_limit_id],
            slots=1,
        )

        ctx = await initialize_orchestration(
            session,
            "flow",
            *running_transition,
            deployment_id=deployment.id,
            initial_details={"deployment_concurrency_lease_id": str(lease.id)},
            client_version="3.5.0",
        )

        async with contextlib.AsyncExitStack() as stack:
            ctx = await stack.enter_async_context(
                ValidateDeploymentConcurrencyAtRunning(ctx, *running_transition)
            )
            await ctx.validate_proposed_state()

        assert ctx.response_status == SetStateStatus.ACCEPT
        assert ctx.proposed_state is not None
        # Should have a new lease ID after re-acquisition
        new_lease_id = ctx.proposed_state.state_details.deployment_concurrency_lease_id
        assert new_lease_id is not None
        assert new_lease_id != lease.id

    async def test_cancels_when_no_slots_available(
        self,
        session: AsyncSession,
        initialize_orchestration,
        flow: orm_models.Flow,
    ):
        """Test that flow is cancelled when no slots available after lease expiry."""
        deployment = await self.create_deployment_with_concurrency_limit(
            session, 1, flow
        )
        running_transition = (states.StateType.PENDING, states.StateType.RUNNING)

        # Create first lease and let flow1 acquire a slot
        assert deployment.concurrency_limit_id is not None

        # Flow1 initially had a slot
        await models.concurrency_limits_v2.bulk_increment_active_slots(
            session=session,
            concurrency_limit_ids=[deployment.concurrency_limit_id],
            slots=1,
        )

        lease_storage = get_concurrency_lease_storage()
        lease1 = await lease_storage.create_lease(
            resource_ids=[deployment.concurrency_limit_id],
            ttl=datetime.timedelta(seconds=60),
            metadata=ConcurrencyLimitLeaseMetadata(
                slots=1,
                holder=ConcurrencyLeaseHolder(type="flow_run", id=str(uuid4())),
            ),
        )

        # Simulate lease expiry by revoking it (but slot remains occupied by another flow)
        await lease_storage.revoke_lease(lease1.id)
        # Keep the slot occupied to simulate another flow taking it

        ctx = await initialize_orchestration(
            session,
            "flow",
            *running_transition,
            deployment_id=deployment.id,
            initial_details={"deployment_concurrency_lease_id": str(lease1.id)},
            client_version="3.5.0",
        )

        async with contextlib.AsyncExitStack() as stack:
            ctx = await stack.enter_async_context(
                ValidateDeploymentConcurrencyAtRunning(ctx, *running_transition)
            )
            await ctx.validate_proposed_state()

        assert ctx.response_status == SetStateStatus.REJECT
        assert ctx.validated_state is not None
        assert ctx.validated_state.type == states.StateType.CANCELLED
        assert ctx.validated_state.message is not None
        assert "concurrency slot lost" in ctx.validated_state.message.lower()

    async def test_regression_concurrent_execution_prevention(
        self,
        session: AsyncSession,
        initialize_orchestration,
        flow: orm_models.Flow,
    ):
        """
        Regression test for the core bug: Ensure no concurrency violation occurs
        when a lease expires and another flow takes the slot.

        Scenario:
        1. Flow1 goes PENDING with lease
        2. Lease expires (simulated by revocation)
        3. Flow2 acquires the freed slot
        4. Flow1 tries to go RUNNING
        5. Flow1 should be cancelled (not allowed to run)
        """
        deployment = await self.create_deployment_with_concurrency_limit(
            session, 1, flow
        )
        running_transition = (states.StateType.PENDING, states.StateType.RUNNING)

        # Flow1 gets a lease and slot
        assert deployment.concurrency_limit_id is not None

        # First increment slots for flow1
        await models.concurrency_limits_v2.bulk_increment_active_slots(
            session=session,
            concurrency_limit_ids=[deployment.concurrency_limit_id],
            slots=1,
        )

        lease_storage = get_concurrency_lease_storage()
        flow1_lease = await lease_storage.create_lease(
            resource_ids=[deployment.concurrency_limit_id],
            ttl=datetime.timedelta(seconds=60),
            metadata=ConcurrencyLimitLeaseMetadata(
                slots=1,
                holder=ConcurrencyLeaseHolder(type="flow_run", id=str(uuid4())),
            ),
        )

        # Simulate lease expiry by revoking (reaper would do this)
        # This also decrements the active slots
        await lease_storage.revoke_lease(flow1_lease.id)
        await models.concurrency_limits_v2.bulk_decrement_active_slots(
            session=session,
            concurrency_limit_ids=[deployment.concurrency_limit_id],
            slots=1,
        )

        # Flow2 now acquires the freed slot
        flow2_acquired = await models.concurrency_limits_v2.bulk_increment_active_slots(
            session=session,
            concurrency_limit_ids=[deployment.concurrency_limit_id],
            slots=1,
        )
        assert flow2_acquired, "Flow2 should be able to acquire the slot"

        # Flow2 gets its own lease
        await lease_storage.create_lease(
            resource_ids=[deployment.concurrency_limit_id],
            ttl=datetime.timedelta(seconds=60),
            metadata=ConcurrencyLimitLeaseMetadata(
                slots=1,
                holder=ConcurrencyLeaseHolder(type="flow_run", id=str(uuid4())),
            ),
        )

        # Now Flow1 tries to transition to RUNNING
        ctx = await initialize_orchestration(
            session,
            "flow",
            *running_transition,
            deployment_id=deployment.id,
            initial_details={"deployment_concurrency_lease_id": str(flow1_lease.id)},
            client_version="3.5.0",
        )

        async with contextlib.AsyncExitStack() as stack:
            ctx = await stack.enter_async_context(
                ValidateDeploymentConcurrencyAtRunning(ctx, *running_transition)
            )
            await ctx.validate_proposed_state()

        # Flow1 should be cancelled
        assert ctx.response_status == SetStateStatus.REJECT
        assert ctx.validated_state is not None
        assert ctx.validated_state.type == states.StateType.CANCELLED
        assert ctx.validated_state.message is not None
        assert "concurrency slot lost" in ctx.validated_state.message.lower()

        # Verify that only 1 slot is active (Flow2's slot)
        limit = await models.concurrency_limits_v2.read_concurrency_limit(
            session=session,
            concurrency_limit_id=deployment.concurrency_limit_id,
        )
        assert limit is not None
        assert limit.active_slots == 1, "Only Flow2 should have an active slot"

    @pytest.mark.xfail(
        strict=True,
        raises=ExpectedDeploymentConcurrencyReacquisitionLeak,
        reason="A later WAIT leaves the reacquired lease and slot orphaned",
    )
    async def test_full_policy_wait_after_reacquisition_releases_capacity(
        self,
        session: AsyncSession,
        initialize_orchestration,
        flow: orm_models.Flow,
    ):
        deployment = await self.create_deployment_with_concurrency_limit(
            session, 1, flow
        )
        assert deployment.concurrency_limit_id is not None
        limit_id = deployment.concurrency_limit_id

        acquired = await models.concurrency_limits_v2.bulk_increment_active_slots(
            session=session,
            concurrency_limit_ids=[limit_id],
            slots=1,
        )
        assert acquired
        await session.commit()

        lease_storage = get_concurrency_lease_storage()
        old_lease = await lease_storage.create_lease(
            resource_ids=[limit_id],
            ttl=datetime.timedelta(seconds=-1),
            metadata=ConcurrencyLimitLeaseMetadata(slots=1),
        )
        await revoke_expired_lease(
            old_lease.id,
            db=provide_database_interface(),
            lease_storage=lease_storage,
        )
        assert await lease_storage.read_lease(old_lease.id) is None

        running_transition = (states.StateType.PENDING, states.StateType.RUNNING)
        ctx = await initialize_orchestration(
            session,
            "flow",
            *running_transition,
            deployment_id=deployment.id,
            initial_details={
                "deployment_concurrency_lease_id": old_lease.id,
                "scheduled_time": datetime.datetime.now(datetime.timezone.utc)
                + datetime.timedelta(minutes=5),
            },
            client_version="3.5.0",
        )

        async with contextlib.AsyncExitStack() as stack:
            for rule in CoreFlowPolicy.compile_transition_rules(
                ctx.initial_state_type, ctx.proposed_state_type
            ):
                ctx = await stack.enter_async_context(rule(ctx, *running_transition))
            await ctx.validate_proposed_state()

        assert ctx.response_status == SetStateStatus.WAIT
        assert ctx.validated_state is not None
        assert ctx.validated_state.type == states.StateType.PENDING
        assert (
            ctx.validated_state.state_details.deployment_concurrency_lease_id
            == old_lease.id
        )
        await session.commit()

        async with provide_database_interface().session_context() as read_session:
            persisted_run = await models.flow_runs.read_flow_run(
                session=read_session,
                flow_run_id=ctx.run.id,
            )
            assert persisted_run is not None
            assert persisted_run.state is not None
            persisted_state = persisted_run.state.as_state()
            assert persisted_state.type == states.StateType.PENDING
            assert (
                persisted_state.state_details.deployment_concurrency_lease_id
                == old_lease.id
            )

            limit = await models.concurrency_limits_v2.read_concurrency_limit(
                session=read_session,
                concurrency_limit_id=limit_id,
            )
            assert limit is not None

        active_lease_ids = await lease_storage.read_active_lease_ids()
        if limit.active_slots == 0 and not active_lease_ids:
            return

        assert limit.active_slots == 1
        assert len(active_lease_ids) == 1
        replacement_lease_id = active_lease_ids[0]
        assert replacement_lease_id != old_lease.id
        replacement_lease = await lease_storage.read_lease(replacement_lease_id)
        assert replacement_lease is not None
        assert replacement_lease.resource_ids == [limit_id]
        assert replacement_lease_id != (
            persisted_state.state_details.deployment_concurrency_lease_id
        )
        raise ExpectedDeploymentConcurrencyReacquisitionLeak

    async def test_full_policy_missing_lease_release_preserves_replacement_slot(
        self,
        session: AsyncSession,
        initialize_orchestration,
        flow: orm_models.Flow,
    ):
        deployment = await self.create_deployment_with_concurrency_limit(
            session, 1, flow
        )
        assert deployment.concurrency_limit_id is not None
        limit_id = deployment.concurrency_limit_id

        acquired = await models.concurrency_limits_v2.bulk_increment_active_slots(
            session=session,
            concurrency_limit_ids=[limit_id],
            slots=1,
        )
        assert acquired
        await session.commit()

        lease_storage = get_concurrency_lease_storage()
        old_lease = await lease_storage.create_lease(
            resource_ids=[limit_id],
            ttl=datetime.timedelta(seconds=-1),
            metadata=ConcurrencyLimitLeaseMetadata(slots=1),
        )
        await revoke_expired_lease(
            old_lease.id,
            db=provide_database_interface(),
            lease_storage=lease_storage,
        )

        replacement_acquired = (
            await models.concurrency_limits_v2.bulk_increment_active_slots(
                session=session,
                concurrency_limit_ids=[limit_id],
                slots=1,
            )
        )
        assert replacement_acquired
        await session.commit()
        replacement_lease = await lease_storage.create_lease(
            resource_ids=[limit_id],
            ttl=datetime.timedelta(minutes=5),
            metadata=ConcurrencyLimitLeaseMetadata(slots=1),
        )

        running_transition = (states.StateType.PENDING, states.StateType.RUNNING)
        ctx = await initialize_orchestration(
            session,
            "flow",
            *running_transition,
            deployment_id=deployment.id,
            initial_details={"deployment_concurrency_lease_id": old_lease.id},
            client_version="3.5.0",
        )

        async with contextlib.AsyncExitStack() as stack:
            for rule in CoreFlowPolicy.compile_transition_rules(
                ctx.initial_state_type, ctx.proposed_state_type
            ):
                ctx = await stack.enter_async_context(rule(ctx, *running_transition))
            await ctx.validate_proposed_state()

        assert ctx.response_status == SetStateStatus.REJECT
        assert ctx.validated_state is not None
        assert ctx.validated_state.type == states.StateType.CANCELLED
        assert await lease_storage.read_lease(replacement_lease.id) is not None

        limit = await models.concurrency_limits_v2.read_concurrency_limit(
            session=session,
            concurrency_limit_id=limit_id,
        )
        assert limit is not None
        await session.refresh(limit)
        if limit.active_slots != 1:
            raise ExpectedDeploymentConcurrencyReleaseRace

    @pytest.mark.xfail(
        strict=True,
        raises=ExpectedDeploymentConcurrencyReleaseRace,
        reason="Terminal release and the reaper can decrement the same lease twice",
    )
    async def test_terminal_release_racing_reaper_preserves_replacement_slot(
        self,
        session: AsyncSession,
        initialize_orchestration,
        flow: orm_models.Flow,
        monkeypatch: pytest.MonkeyPatch,
    ):
        deployment = await self.create_deployment_with_concurrency_limit(
            session, 1, flow
        )
        assert deployment.concurrency_limit_id is not None
        limit_id = deployment.concurrency_limit_id

        acquired = await models.concurrency_limits_v2.bulk_increment_active_slots(
            session=session,
            concurrency_limit_ids=[limit_id],
            slots=1,
        )
        assert acquired
        await session.commit()

        lease_storage = get_concurrency_lease_storage()
        old_lease = await lease_storage.create_lease(
            resource_ids=[limit_id],
            ttl=datetime.timedelta(seconds=-1),
            metadata=ConcurrencyLimitLeaseMetadata(slots=1),
        )

        original_read_lease = lease_storage.read_lease
        terminal_read_complete = asyncio.Event()
        resume_terminal_release = asyncio.Event()
        pause_next_read = True

        async def read_lease_with_terminal_barrier(lease_id: UUID):
            nonlocal pause_next_read
            lease = await original_read_lease(lease_id)
            if lease_id == old_lease.id and pause_next_read:
                pause_next_read = False
                terminal_read_complete.set()
                await resume_terminal_release.wait()
            return lease

        monkeypatch.setattr(
            lease_storage, "read_lease", read_lease_with_terminal_barrier
        )

        db = provide_database_interface()
        completed_transition = (
            states.StateType.RUNNING,
            states.StateType.COMPLETED,
        )

        async def run_terminal_transition() -> SetStateStatus:
            async with db.session_context() as terminal_session:
                ctx = await initialize_orchestration(
                    terminal_session,
                    "flow",
                    *completed_transition,
                    deployment_id=deployment.id,
                    initial_details={"deployment_concurrency_lease_id": old_lease.id},
                    client_version="3.5.0",
                )

                async with contextlib.AsyncExitStack() as stack:
                    for rule in CoreFlowPolicy.compile_transition_rules(
                        ctx.initial_state_type, ctx.proposed_state_type
                    ):
                        ctx = await stack.enter_async_context(
                            rule(ctx, *completed_transition)
                        )
                    await ctx.validate_proposed_state()
                    # SQLite cannot reproduce the PostgreSQL interleaving
                    # while retaining this state-write lock. Commit the test
                    # state before the after-transition release barrier.
                    await terminal_session.commit()

                await terminal_session.commit()
                return ctx.response_status

        terminal_transition = asyncio.create_task(run_terminal_transition())
        replacement_lease = None
        terminal_status = None
        try:
            await asyncio.wait_for(terminal_read_complete.wait(), timeout=5)

            await revoke_expired_lease(
                old_lease.id,
                db=db,
                lease_storage=lease_storage,
            )

            async with db.session_context(
                begin_transaction=True
            ) as replacement_session:
                replacement_acquired = (
                    await models.concurrency_limits_v2.bulk_increment_active_slots(
                        session=replacement_session,
                        concurrency_limit_ids=[limit_id],
                        slots=1,
                    )
                )
                assert replacement_acquired

            replacement_lease = await lease_storage.create_lease(
                resource_ids=[limit_id],
                ttl=datetime.timedelta(minutes=5),
                metadata=ConcurrencyLimitLeaseMetadata(slots=1),
            )
        finally:
            resume_terminal_release.set()
            terminal_status = await asyncio.wait_for(terminal_transition, timeout=5)

        assert terminal_status == SetStateStatus.ACCEPT
        assert replacement_lease is not None
        assert await lease_storage.read_lease(replacement_lease.id) is not None

        async with db.session_context() as verification_session:
            limit = await models.concurrency_limits_v2.read_concurrency_limit(
                session=verification_session,
                concurrency_limit_id=limit_id,
            )
            assert limit is not None
            if limit.active_slots != 1:
                raise ExpectedDeploymentConcurrencyReleaseRace

    @pytest.mark.xfail(
        strict=True,
        raises=ExpectedDeploymentConcurrencyReleaseRace,
        reason="Flow-run deletion leaves its lease able to decrement replacement capacity",
    )
    @pytest.mark.parametrize("delete_many", [False, True], ids=["single", "bulk"])
    async def test_flow_run_deletion_reaper_preserves_replacement_slot(
        self,
        session: AsyncSession,
        flow: orm_models.Flow,
        delete_many: bool,
    ):
        deployment = await self.create_deployment_with_concurrency_limit(
            session, 1, flow
        )
        assert deployment.concurrency_limit_id is not None
        limit_id = deployment.concurrency_limit_id

        acquired = await models.concurrency_limits_v2.bulk_increment_active_slots(
            session=session,
            concurrency_limit_ids=[limit_id],
            slots=1,
        )
        assert acquired

        lease_storage = get_concurrency_lease_storage()
        old_lease = await lease_storage.create_lease(
            resource_ids=[limit_id],
            ttl=datetime.timedelta(seconds=-1),
            metadata=ConcurrencyLimitLeaseMetadata(slots=1),
        )
        flow_run = await models.flow_runs.create_flow_run(
            session=session,
            flow_run=schemas.core.FlowRun(
                flow_id=flow.id,
                deployment_id=deployment.id,
                state=states.State(
                    type=states.StateType.RUNNING,
                    state_details=states.StateDetails(
                        deployment_concurrency_lease_id=old_lease.id
                    ),
                ),
            ),
        )
        await session.commit()

        if delete_many:
            assert await models.flow_runs.delete_flow_runs(
                session=session,
                flow_run_ids=[flow_run.id],
            ) == [flow_run.id]
        else:
            assert await models.flow_runs.delete_flow_run(
                session=session,
                flow_run_id=flow_run.id,
            )
        await session.commit()

        replacement_acquired = (
            await models.concurrency_limits_v2.bulk_increment_active_slots(
                session=session,
                concurrency_limit_ids=[limit_id],
                slots=1,
            )
        )
        assert replacement_acquired
        await session.commit()
        replacement_lease = await lease_storage.create_lease(
            resource_ids=[limit_id],
            ttl=datetime.timedelta(minutes=5),
            metadata=ConcurrencyLimitLeaseMetadata(slots=1),
        )

        await revoke_expired_lease(
            old_lease.id,
            db=provide_database_interface(),
            lease_storage=lease_storage,
        )

        assert await lease_storage.read_lease(replacement_lease.id) is not None
        async with provide_database_interface().session_context() as read_session:
            limit = await models.concurrency_limits_v2.read_concurrency_limit(
                session=read_session,
                concurrency_limit_id=limit_id,
            )
            assert limit is not None
            if limit.active_slots != 1:
                raise ExpectedDeploymentConcurrencyReleaseRace

    async def test_skips_validation_for_old_client_versions(
        self,
        session: AsyncSession,
        initialize_orchestration,
        flow: orm_models.Flow,
    ):
        """Test that validation is skipped for client versions < 3.4.11."""
        deployment = await self.create_deployment_with_concurrency_limit(
            session, 1, flow
        )
        running_transition = (states.StateType.PENDING, states.StateType.RUNNING)

        # Create and expire a lease
        assert deployment.concurrency_limit_id is not None
        lease_storage = get_concurrency_lease_storage()
        lease = await lease_storage.create_lease(
            resource_ids=[deployment.concurrency_limit_id],
            ttl=datetime.timedelta(seconds=60),
            metadata=ConcurrencyLimitLeaseMetadata(
                slots=1,
                holder=ConcurrencyLeaseHolder(type="flow_run", id=str(uuid4())),
            ),
        )
        # Expire the lease by revoking it
        await lease_storage.revoke_lease(lease.id)

        # Old client version should skip validation and succeed
        ctx = await initialize_orchestration(
            session,
            "flow",
            *running_transition,
            deployment_id=deployment.id,
            initial_details={"deployment_concurrency_lease_id": str(lease.id)},
            client_version="3.4.10",  # Old version
        )

        async with contextlib.AsyncExitStack() as stack:
            for rule in CoreFlowPolicy.compile_transition_rules(
                ctx.initial_state_type, ctx.proposed_state_type
            ):
                await stack.enter_async_context(rule(ctx, *running_transition))

            await ctx.validate_proposed_state()

        # Should succeed despite expired lease because validation was skipped
        assert ctx.response_status == SetStateStatus.ACCEPT
        # The lease ID should be copied during the transition since validation was skipped
        assert ctx.proposed_state is not None
        assert (
            ctx.proposed_state.state_details.deployment_concurrency_lease_id == lease.id
        )
        # Note: RemoveDeploymentConcurrencyLeaseForOldClientVersions will remove the lease
        # in its after_transition hook, but that's not reflected in proposed_state

    async def test_default_client_version_to_2_0_0(
        self,
        session: AsyncSession,
        initialize_orchestration,
        flow: orm_models.Flow,
    ):
        """Test that missing client version defaults to 2.0.0 and skips validation."""
        deployment = await self.create_deployment_with_concurrency_limit(
            session, 1, flow
        )
        running_transition = (states.StateType.PENDING, states.StateType.RUNNING)

        # Create and expire a lease
        assert deployment.concurrency_limit_id is not None
        lease_storage = get_concurrency_lease_storage()
        lease = await lease_storage.create_lease(
            resource_ids=[deployment.concurrency_limit_id],
            ttl=datetime.timedelta(seconds=60),
            metadata=ConcurrencyLimitLeaseMetadata(
                slots=1,
                holder=ConcurrencyLeaseHolder(type="flow_run", id=str(uuid4())),
            ),
        )
        # Expire the lease by revoking it
        await lease_storage.revoke_lease(lease.id)

        # No client version provided - should default to 2.0.0
        ctx = await initialize_orchestration(
            session,
            "flow",
            *running_transition,
            deployment_id=deployment.id,
            initial_details={"deployment_concurrency_lease_id": str(lease.id)},
            # No client_version in parameters
        )

        async with contextlib.AsyncExitStack() as stack:
            ctx = await stack.enter_async_context(
                ValidateDeploymentConcurrencyAtRunning(ctx, *running_transition)
            )
            await ctx.validate_proposed_state()

        # Should succeed and just copy the lease ID (no validation for old version)
        assert ctx.response_status == SetStateStatus.ACCEPT
        assert ctx.proposed_state is not None
        # Lease ID should be copied even though it's expired (no validation occurred)
        assert (
            ctx.proposed_state.state_details.deployment_concurrency_lease_id == lease.id
        )

    async def test_concurrent_reacquisition_only_one_succeeds(
        self,
        session: AsyncSession,
        initialize_orchestration,
        flow: orm_models.Flow,
    ):
        """Test that when multiple flows try to re-acquire after expiry, only one succeeds."""
        deployment = await self.create_deployment_with_concurrency_limit(
            session, 1, flow
        )
        running_transition = (states.StateType.PENDING, states.StateType.RUNNING)

        # Create two flows with leases
        assert deployment.concurrency_limit_id is not None
        lease_storage = get_concurrency_lease_storage()

        # Create leases for both flows
        lease1 = await lease_storage.create_lease(
            resource_ids=[deployment.concurrency_limit_id],
            ttl=datetime.timedelta(seconds=60),
            metadata=ConcurrencyLimitLeaseMetadata(
                slots=1,
                holder=ConcurrencyLeaseHolder(type="flow_run", id=str(uuid4())),
            ),
        )
        lease2 = await lease_storage.create_lease(
            resource_ids=[deployment.concurrency_limit_id],
            ttl=datetime.timedelta(seconds=60),
            metadata=ConcurrencyLimitLeaseMetadata(
                slots=1,
                holder=ConcurrencyLeaseHolder(type="flow_run", id=str(uuid4())),
            ),
        )

        # Expire both leases
        await lease_storage.revoke_lease(lease1.id)
        await lease_storage.revoke_lease(lease2.id)

        # Set up two orchestration contexts
        ctx1 = await initialize_orchestration(
            session,
            "flow",
            *running_transition,
            deployment_id=deployment.id,
            initial_details={"deployment_concurrency_lease_id": str(lease1.id)},
            client_version="3.5.0",
        )
        ctx2 = await initialize_orchestration(
            session,
            "flow",
            *running_transition,
            deployment_id=deployment.id,
            initial_details={"deployment_concurrency_lease_id": str(lease2.id)},
            client_version="3.5.0",
        )

        # Try to transition both to RUNNING
        # First one should succeed in re-acquiring
        async with contextlib.AsyncExitStack() as stack:
            ctx1 = await stack.enter_async_context(
                ValidateDeploymentConcurrencyAtRunning(ctx1, *running_transition)
            )
            await ctx1.validate_proposed_state()

        assert ctx1.response_status == SetStateStatus.ACCEPT
        assert ctx1.proposed_state is not None
        new_lease_id1 = (
            ctx1.proposed_state.state_details.deployment_concurrency_lease_id
        )
        assert new_lease_id1 is not None
        assert new_lease_id1 != lease1.id  # Got a new lease

        # Second one should be cancelled (no slots available)
        async with contextlib.AsyncExitStack() as stack:
            ctx2 = await stack.enter_async_context(
                ValidateDeploymentConcurrencyAtRunning(ctx2, *running_transition)
            )
            await ctx2.validate_proposed_state()

        assert ctx2.response_status == SetStateStatus.REJECT
        assert ctx2.validated_state is not None
        assert ctx2.validated_state.type == states.StateType.CANCELLED
        assert ctx2.validated_state.message is not None
        assert "concurrency slot lost" in ctx2.validated_state.message.lower()

    async def test_handles_no_lease_id(
        self,
        session: AsyncSession,
        initialize_orchestration,
        flow: orm_models.Flow,
    ):
        """Test that rule handles case when there's no lease ID."""
        deployment = await self.create_deployment_with_concurrency_limit(
            session, 1, flow
        )
        running_transition = (states.StateType.PENDING, states.StateType.RUNNING)

        ctx = await initialize_orchestration(
            session,
            "flow",
            *running_transition,
            deployment_id=deployment.id,
            initial_details={},  # No lease ID
            client_version="3.5.0",
        )

        async with contextlib.AsyncExitStack() as stack:
            ctx = await stack.enter_async_context(
                ValidateDeploymentConcurrencyAtRunning(ctx, *running_transition)
            )
            await ctx.validate_proposed_state()

        assert ctx.response_status == SetStateStatus.ACCEPT
        assert ctx.proposed_state is not None
        assert ctx.proposed_state.state_details.deployment_concurrency_lease_id is None

    async def test_handles_no_deployment_concurrency_limit(
        self,
        session: AsyncSession,
        initialize_orchestration,
        flow: orm_models.Flow,
    ):
        """Test that rule handles deployments without concurrency limits."""
        # Create deployment without concurrency limit
        deployment_schema = schemas.core.Deployment(
            name=f"test-deployment-{uuid4()}",
            flow_id=flow.id,
        )
        deployment = await models.deployments.create_deployment(
            session=session,
            deployment=deployment_schema,
        )
        await session.flush()

        running_transition = (states.StateType.PENDING, states.StateType.RUNNING)

        # Create a dummy lease ID (shouldn't be validated since no limit exists)
        fake_lease_id = str(uuid4())

        ctx = await initialize_orchestration(
            session,
            "flow",
            *running_transition,
            deployment_id=deployment.id,
            initial_details={"deployment_concurrency_lease_id": fake_lease_id},
            client_version="3.5.0",
        )

        async with contextlib.AsyncExitStack() as stack:
            ctx = await stack.enter_async_context(
                ValidateDeploymentConcurrencyAtRunning(ctx, *running_transition)
            )
            await ctx.validate_proposed_state()

        assert ctx.response_status == SetStateStatus.ACCEPT
        assert ctx.proposed_state is not None
        # Lease ID should be copied even though deployment has no limit
        assert ctx.proposed_state.state_details.deployment_concurrency_lease_id == UUID(
            fake_lease_id
        )

    async def test_running_to_running_renews_valid_lease(
        self,
        session: AsyncSession,
        initialize_orchestration,
        flow: orm_models.Flow,
    ):
        """Restarted runs proposing RUNNING -> RUNNING renew a still-valid lease."""
        deployment = await self.create_deployment_with_concurrency_limit(
            session, 1, flow, grace_period=300
        )
        assert deployment.concurrency_limit_id is not None

        lease_storage = get_concurrency_lease_storage()
        lease = await lease_storage.create_lease(
            resource_ids=[deployment.concurrency_limit_id],
            ttl=datetime.timedelta(seconds=30),
            metadata=ConcurrencyLimitLeaseMetadata(
                slots=1,
                holder=ConcurrencyLeaseHolder(type="flow_run", id=str(uuid4())),
            ),
        )
        original_expiration = lease.expiration

        running_transition = (states.StateType.RUNNING, states.StateType.RUNNING)
        ctx = await initialize_orchestration(
            session,
            "flow",
            *running_transition,
            deployment_id=deployment.id,
            initial_details={"deployment_concurrency_lease_id": lease.id},
            client_version="3.5.0",
        )

        async with contextlib.AsyncExitStack() as stack:
            for rule in CoreFlowPolicy.compile_transition_rules(
                ctx.initial_state_type, ctx.proposed_state_type
            ):
                ctx = await stack.enter_async_context(rule(ctx, *running_transition))
            await ctx.validate_proposed_state()

        assert ctx.response_status == SetStateStatus.ACCEPT
        assert ctx.validated_state is not None
        assert (
            ctx.validated_state.state_details.deployment_concurrency_lease_id
            == lease.id
        )
        renewed_lease = await lease_storage.read_lease(lease.id)
        assert renewed_lease is not None
        assert renewed_lease.expiration > original_expiration

    async def test_running_to_running_reacquires_slot_after_lease_expiry(
        self,
        session: AsyncSession,
        initialize_orchestration,
        flow: orm_models.Flow,
    ):
        """
        Restarted runs proposing RUNNING -> RUNNING reacquire an expired lease
        when capacity is free.
        """
        deployment = await self.create_deployment_with_concurrency_limit(
            session, 1, flow
        )
        assert deployment.concurrency_limit_id is not None
        limit_id = deployment.concurrency_limit_id

        acquired = await models.concurrency_limits_v2.bulk_increment_active_slots(
            session=session,
            concurrency_limit_ids=[limit_id],
            slots=1,
        )
        assert acquired
        await session.commit()

        lease_storage = get_concurrency_lease_storage()
        old_lease = await lease_storage.create_lease(
            resource_ids=[limit_id],
            ttl=datetime.timedelta(seconds=-1),
            metadata=ConcurrencyLimitLeaseMetadata(
                slots=1,
                holder=ConcurrencyLeaseHolder(type="flow_run", id=str(uuid4())),
            ),
        )
        await revoke_expired_lease(
            old_lease.id,
            db=provide_database_interface(),
            lease_storage=lease_storage,
        )
        assert await lease_storage.read_lease(old_lease.id) is None

        running_transition = (states.StateType.RUNNING, states.StateType.RUNNING)
        ctx = await initialize_orchestration(
            session,
            "flow",
            *running_transition,
            deployment_id=deployment.id,
            initial_details={"deployment_concurrency_lease_id": old_lease.id},
            client_version="3.5.0",
        )

        async with contextlib.AsyncExitStack() as stack:
            for rule in CoreFlowPolicy.compile_transition_rules(
                ctx.initial_state_type, ctx.proposed_state_type
            ):
                ctx = await stack.enter_async_context(rule(ctx, *running_transition))
            await ctx.validate_proposed_state()

        assert ctx.response_status == SetStateStatus.ACCEPT
        assert ctx.validated_state is not None
        new_lease_id = ctx.validated_state.state_details.deployment_concurrency_lease_id
        assert new_lease_id is not None
        assert new_lease_id != old_lease.id
        assert await lease_storage.read_lease(new_lease_id) is not None

        limit = await models.concurrency_limits_v2.read_concurrency_limit(
            session=session,
            concurrency_limit_id=limit_id,
        )
        assert limit is not None
        await session.refresh(limit)
        assert limit.active_slots == 1

    async def test_running_to_running_full_policy_missing_lease_release_preserves_replacement_slot(
        self,
        session: AsyncSession,
        initialize_orchestration,
        flow: orm_models.Flow,
    ):
        """
        Rejecting a restarted RUNNING -> RUNNING run must not decrement another
        run's active slot.
        """
        deployment = await self.create_deployment_with_concurrency_limit(
            session, 1, flow
        )
        assert deployment.concurrency_limit_id is not None
        limit_id = deployment.concurrency_limit_id

        acquired = await models.concurrency_limits_v2.bulk_increment_active_slots(
            session=session,
            concurrency_limit_ids=[limit_id],
            slots=1,
        )
        assert acquired
        await session.commit()

        lease_storage = get_concurrency_lease_storage()
        old_lease = await lease_storage.create_lease(
            resource_ids=[limit_id],
            ttl=datetime.timedelta(seconds=-1),
            metadata=ConcurrencyLimitLeaseMetadata(slots=1),
        )
        await revoke_expired_lease(
            old_lease.id,
            db=provide_database_interface(),
            lease_storage=lease_storage,
        )

        replacement_acquired = (
            await models.concurrency_limits_v2.bulk_increment_active_slots(
                session=session,
                concurrency_limit_ids=[limit_id],
                slots=1,
            )
        )
        assert replacement_acquired
        await session.commit()
        replacement_lease = await lease_storage.create_lease(
            resource_ids=[limit_id],
            ttl=datetime.timedelta(minutes=5),
            metadata=ConcurrencyLimitLeaseMetadata(slots=1),
        )

        running_transition = (states.StateType.RUNNING, states.StateType.RUNNING)
        ctx = await initialize_orchestration(
            session,
            "flow",
            *running_transition,
            deployment_id=deployment.id,
            initial_details={"deployment_concurrency_lease_id": old_lease.id},
            client_version="3.5.0",
        )

        async with contextlib.AsyncExitStack() as stack:
            for rule in CoreFlowPolicy.compile_transition_rules(
                ctx.initial_state_type, ctx.proposed_state_type
            ):
                ctx = await stack.enter_async_context(rule(ctx, *running_transition))
            await ctx.validate_proposed_state()

        assert ctx.response_status == SetStateStatus.REJECT
        assert ctx.validated_state is not None
        assert ctx.validated_state.type == states.StateType.CANCELLED
        assert await lease_storage.read_lease(replacement_lease.id) is not None

        limit = await models.concurrency_limits_v2.read_concurrency_limit(
            session=session,
            concurrency_limit_id=limit_id,
        )
        assert limit is not None
        await session.refresh(limit)
        assert limit.active_slots == 1

    async def test_running_to_running_preserves_longer_live_lease_deadline(
        self,
        session: AsyncSession,
        initialize_orchestration,
        flow: orm_models.Flow,
    ):
        """Non-forced RUNNING -> RUNNING must not shorten a 300s runtime lease to grace_period."""
        deployment = await self.create_deployment_with_concurrency_limit(
            session, 1, flow, grace_period=60
        )
        assert deployment.concurrency_limit_id is not None

        lease_storage = get_concurrency_lease_storage()
        lease = await lease_storage.create_lease(
            resource_ids=[deployment.concurrency_limit_id],
            ttl=datetime.timedelta(seconds=300),
            metadata=ConcurrencyLimitLeaseMetadata(
                slots=1,
                holder=ConcurrencyLeaseHolder(type="flow_run", id=str(uuid4())),
            ),
        )
        original_expiration = lease.expiration

        running_transition = (states.StateType.RUNNING, states.StateType.RUNNING)
        ctx = await initialize_orchestration(
            session,
            "flow",
            *running_transition,
            deployment_id=deployment.id,
            initial_details={"deployment_concurrency_lease_id": lease.id},
            client_version="3.5.0",
        )

        async with contextlib.AsyncExitStack() as stack:
            ctx = await stack.enter_async_context(
                ValidateDeploymentConcurrencyAtRunning(ctx, *running_transition)
            )
            await ctx.validate_proposed_state()

        assert ctx.response_status == SetStateStatus.ACCEPT
        renewed_lease = await lease_storage.read_lease(lease.id)
        assert renewed_lease is not None
        assert renewed_lease.expiration >= original_expiration - datetime.timedelta(
            seconds=1
        )

    async def test_full_policy_lost_lease_on_restart_releases_orphaned_slot(
        self,
        session: AsyncSession,
        initialize_orchestration,
        flow: orm_models.Flow,
    ):
        """Lost in-memory leases with no replacement lease release their SQL slot on rejection."""
        deployment = await self.create_deployment_with_concurrency_limit(
            session, 1, flow
        )
        assert deployment.concurrency_limit_id is not None
        limit_id = deployment.concurrency_limit_id

        acquired = await models.concurrency_limits_v2.bulk_increment_active_slots(
            session=session,
            concurrency_limit_ids=[limit_id],
            slots=1,
        )
        assert acquired
        await session.commit()

        lease_storage = get_concurrency_lease_storage()
        lost_lease = await lease_storage.create_lease(
            resource_ids=[limit_id],
            ttl=datetime.timedelta(minutes=5),
            metadata=ConcurrencyLimitLeaseMetadata(slots=1),
        )
        # Simulate an in-memory lease store restart where lease records vanish
        # while the SQL active_slots count remains persisted.
        await lease_storage.revoke_lease(lost_lease.id)

        running_transition = (states.StateType.PENDING, states.StateType.RUNNING)
        ctx = await initialize_orchestration(
            session,
            "flow",
            *running_transition,
            deployment_id=deployment.id,
            initial_details={"deployment_concurrency_lease_id": lost_lease.id},
            client_version="3.5.0",
        )

        async with contextlib.AsyncExitStack() as stack:
            for rule in CoreFlowPolicy.compile_transition_rules(
                ctx.initial_state_type, ctx.proposed_state_type
            ):
                ctx = await stack.enter_async_context(rule(ctx, *running_transition))
            await ctx.validate_proposed_state()

        assert ctx.response_status == SetStateStatus.REJECT
        assert ctx.validated_state is not None
        assert ctx.validated_state.type == states.StateType.CANCELLED

        limit = await models.concurrency_limits_v2.read_concurrency_limit(
            session=session,
            concurrency_limit_id=limit_id,
        )
        assert limit is not None
        await session.refresh(limit)
        assert limit.active_slots == 0

    async def test_running_to_running_missing_lease_preserves_slot_beyond_100_expired_leases(
        self,
        session: AsyncSession,
        initialize_orchestration,
        flow: orm_models.Flow,
    ):
        """More than 100 expired leases on other limits must not hide an expired replacement lease."""
        deployment = await self.create_deployment_with_concurrency_limit(
            session, 1, flow
        )
        assert deployment.concurrency_limit_id is not None
        limit_id = deployment.concurrency_limit_id

        lease_storage = get_concurrency_lease_storage()
        unrelated_limit_id = uuid4()
        for _ in range(105):
            await lease_storage.create_lease(
                resource_ids=[unrelated_limit_id],
                ttl=datetime.timedelta(seconds=-1),
                metadata=ConcurrencyLimitLeaseMetadata(slots=1),
            )

        acquired = await models.concurrency_limits_v2.bulk_increment_active_slots(
            session=session,
            concurrency_limit_ids=[limit_id],
            slots=1,
        )
        assert acquired
        await session.commit()

        expired_replacement_lease = await lease_storage.create_lease(
            resource_ids=[limit_id],
            ttl=datetime.timedelta(seconds=-1),
            metadata=ConcurrencyLimitLeaseMetadata(slots=1),
        )
        reaped_lease_id = uuid4()

        running_transition = (states.StateType.RUNNING, states.StateType.RUNNING)
        ctx = await initialize_orchestration(
            session,
            "flow",
            *running_transition,
            deployment_id=deployment.id,
            initial_details={"deployment_concurrency_lease_id": reaped_lease_id},
            client_version="3.5.0",
        )

        async with contextlib.AsyncExitStack() as stack:
            for rule in CoreFlowPolicy.compile_transition_rules(
                ctx.initial_state_type, ctx.proposed_state_type
            ):
                ctx = await stack.enter_async_context(rule(ctx, *running_transition))
            await ctx.validate_proposed_state()

        assert ctx.response_status == SetStateStatus.REJECT
        assert ctx.validated_state is not None
        assert ctx.validated_state.type == states.StateType.CANCELLED
        assert await lease_storage.read_lease(expired_replacement_lease.id) is not None

        limit = await models.concurrency_limits_v2.read_concurrency_limit(
            session=session,
            concurrency_limit_id=limit_id,
        )
        assert limit is not None
        await session.refresh(limit)
        assert limit.active_slots == 1

    async def test_running_to_running_missing_lease_preserves_mixed_modern_and_legacy_slots(
        self,
        session: AsyncSession,
        initialize_orchestration,
        flow: orm_models.Flow,
    ):
        """A legacy unleased holder and a modern leased holder must both be accounted for."""
        deployment = await self.create_deployment_with_concurrency_limit(
            session, 2, flow
        )
        assert deployment.concurrency_limit_id is not None
        limit_id = deployment.concurrency_limit_id

        lease_storage = get_concurrency_lease_storage()

        # Legacy client (<3.4.11) acquires a slot via PENDING then revokes its
        # lease upon entering RUNNING while retaining the SQL slot.
        legacy_run = await models.flow_runs.create_flow_run(
            session=session,
            flow_run=schemas.core.FlowRun(
                flow_id=flow.id,
                deployment_id=deployment.id,
                state=states.Scheduled(),
            ),
        )
        pending_result = await models.flow_runs.set_flow_run_state(
            session=session,
            flow_run_id=legacy_run.id,
            state=states.Pending(),
            flow_policy=CoreFlowPolicy,
            client_version="3.4.10",
        )
        assert pending_result.state is not None
        legacy_lease_id = (
            pending_result.state.state_details.deployment_concurrency_lease_id
        )
        assert legacy_lease_id is not None
        running_result = await models.flow_runs.set_flow_run_state(
            session=session,
            flow_run_id=legacy_run.id,
            state=states.Running(),
            flow_policy=CoreFlowPolicy,
            client_version="3.4.10",
        )
        assert running_result.state is not None
        await session.commit()
        assert await lease_storage.read_lease(legacy_lease_id) is None

        # Modern holder takes the second slot with an active lease.
        modern_acquired = (
            await models.concurrency_limits_v2.bulk_increment_active_slots(
                session=session,
                concurrency_limit_ids=[limit_id],
                slots=1,
            )
        )
        assert modern_acquired
        await session.commit()
        modern_lease = await lease_storage.create_lease(
            resource_ids=[limit_id],
            ttl=datetime.timedelta(minutes=5),
            metadata=ConcurrencyLimitLeaseMetadata(slots=1),
        )

        # Third modern run whose lease was already reaped proposes RUNNING -> RUNNING.
        reaped_lease_id = uuid4()
        running_transition = (states.StateType.RUNNING, states.StateType.RUNNING)
        ctx = await initialize_orchestration(
            session,
            "flow",
            *running_transition,
            deployment_id=deployment.id,
            initial_details={"deployment_concurrency_lease_id": reaped_lease_id},
            client_version="3.5.0",
        )

        async with contextlib.AsyncExitStack() as stack:
            for rule in CoreFlowPolicy.compile_transition_rules(
                ctx.initial_state_type, ctx.proposed_state_type
            ):
                ctx = await stack.enter_async_context(rule(ctx, *running_transition))
            await ctx.validate_proposed_state()

        assert ctx.response_status == SetStateStatus.REJECT
        assert ctx.validated_state is not None
        assert ctx.validated_state.type == states.StateType.CANCELLED
        assert await lease_storage.read_lease(modern_lease.id) is not None

        limit = await models.concurrency_limits_v2.read_concurrency_limit(
            session=session,
            concurrency_limit_id=limit_id,
        )
        assert limit is not None
        await session.refresh(limit)
        assert limit.active_slots == 2

    async def test_already_reaped_pending_run_does_not_mask_lost_lease_release(
        self,
        session: AsyncSession,
        initialize_orchestration,
        flow: orm_models.Flow,
    ):
        """An already-reaped run remaining PENDING must not block releasing a restarted lease."""
        deployment = await self.create_deployment_with_concurrency_limit(
            session, 1, flow
        )
        assert deployment.concurrency_limit_id is not None
        limit_id = deployment.concurrency_limit_id

        lease_storage = get_concurrency_lease_storage()

        # Run A acquires a slot in PENDING, then its lease is reaped (active_slots -> 0)
        # while Run A remains in PENDING with its old lease ID in state_details.
        run_a = await models.flow_runs.create_flow_run(
            session=session,
            flow_run=schemas.core.FlowRun(
                flow_id=flow.id,
                deployment_id=deployment.id,
                state=states.Scheduled(),
            ),
        )
        run_a_pending = await models.flow_runs.set_flow_run_state(
            session=session,
            flow_run_id=run_a.id,
            state=states.Pending(),
            flow_policy=CoreFlowPolicy,
            client_version="3.5.0",
        )
        assert run_a_pending.state is not None
        run_a_lease_id = (
            run_a_pending.state.state_details.deployment_concurrency_lease_id
        )
        assert run_a_lease_id is not None
        await session.commit()
        await lease_storage.renew_lease(run_a_lease_id, datetime.timedelta(seconds=-1))
        await revoke_expired_lease(
            run_a_lease_id,
            db=provide_database_interface(),
            lease_storage=lease_storage,
        )

        # Run B acquires the slot, then loses its lease in an in-memory restart.
        run_b = await models.flow_runs.create_flow_run(
            session=session,
            flow_run=schemas.core.FlowRun(
                flow_id=flow.id,
                deployment_id=deployment.id,
                state=states.Scheduled(),
            ),
        )
        run_b_pending = await models.flow_runs.set_flow_run_state(
            session=session,
            flow_run_id=run_b.id,
            state=states.Pending(),
            flow_policy=CoreFlowPolicy,
            client_version="3.5.0",
        )
        assert run_b_pending.state is not None
        run_b_lease_id = (
            run_b_pending.state.state_details.deployment_concurrency_lease_id
        )
        assert run_b_lease_id is not None
        await session.commit()
        await lease_storage.revoke_lease(run_b_lease_id)

        running_transition = (states.StateType.PENDING, states.StateType.RUNNING)
        ctx = await initialize_orchestration(
            session,
            "flow",
            *running_transition,
            deployment_id=deployment.id,
            run_override=await models.flow_runs.read_flow_run(session, run_b.id),
            initial_details={"deployment_concurrency_lease_id": run_b_lease_id},
            client_version="3.5.0",
        )

        async with contextlib.AsyncExitStack() as stack:
            for rule in CoreFlowPolicy.compile_transition_rules(
                ctx.initial_state_type, ctx.proposed_state_type
            ):
                ctx = await stack.enter_async_context(rule(ctx, *running_transition))
            await ctx.validate_proposed_state()

        assert ctx.response_status == SetStateStatus.REJECT
        assert ctx.validated_state is not None
        assert ctx.validated_state.type == states.StateType.CANCELLED

        limit = await models.concurrency_limits_v2.read_concurrency_limit(
            session=session,
            concurrency_limit_id=limit_id,
        )
        assert limit is not None
        await session.refresh(limit)
        assert limit.active_slots == 0

    async def test_legacy_unleased_in_process_retry_holder_is_accounted(
        self,
        session: AsyncSession,
        initialize_orchestration,
        flow: orm_models.Flow,
    ):
        """A pre-3.4.11 holder waiting in AwaitingRetry retains its slot in accounting."""
        deployment = await self.create_deployment_with_concurrency_limit(
            session, 2, flow
        )
        assert deployment.concurrency_limit_id is not None
        limit_id = deployment.concurrency_limit_id

        lease_storage = get_concurrency_lease_storage()

        # Legacy (<3.4.11) holder enters RUNNING (revoking lease), then enters AwaitingRetry.
        legacy_run = await models.flow_runs.create_flow_run(
            session=session,
            flow_run=schemas.core.FlowRun(
                flow_id=flow.id,
                deployment_id=deployment.id,
                state=states.Scheduled(),
                empirical_policy=schemas.core.FlowRunPolicy(retries=1, retry_delay=60),
            ),
        )
        await models.flow_runs.set_flow_run_state(
            session=session,
            flow_run_id=legacy_run.id,
            state=states.Pending(),
            flow_policy=CoreFlowPolicy,
            client_version="3.4.10",
        )
        await models.flow_runs.set_flow_run_state(
            session=session,
            flow_run_id=legacy_run.id,
            state=states.Running(),
            flow_policy=CoreFlowPolicy,
            client_version="3.4.10",
        )
        retry_result = await models.flow_runs.set_flow_run_state(
            session=session,
            flow_run_id=legacy_run.id,
            state=states.Failed(),
            flow_policy=CoreFlowPolicy,
            client_version="3.4.10",
        )
        assert retry_result.status == SetStateStatus.REJECT
        assert retry_result.state is not None
        assert retry_result.state.name == "AwaitingRetry"
        await session.commit()

        # Modern holder takes the second slot with an active lease.
        modern_acquired = (
            await models.concurrency_limits_v2.bulk_increment_active_slots(
                session=session,
                concurrency_limit_ids=[limit_id],
                slots=1,
            )
        )
        assert modern_acquired
        await session.commit()
        modern_lease = await lease_storage.create_lease(
            resource_ids=[limit_id],
            ttl=datetime.timedelta(minutes=5),
            metadata=ConcurrencyLimitLeaseMetadata(slots=1),
        )

        # Already-reaped third run proposes RUNNING -> RUNNING and must not decrement.
        reaped_lease_id = uuid4()
        running_transition = (states.StateType.RUNNING, states.StateType.RUNNING)
        ctx = await initialize_orchestration(
            session,
            "flow",
            *running_transition,
            deployment_id=deployment.id,
            initial_details={"deployment_concurrency_lease_id": reaped_lease_id},
            client_version="3.5.0",
        )

        async with contextlib.AsyncExitStack() as stack:
            for rule in CoreFlowPolicy.compile_transition_rules(
                ctx.initial_state_type, ctx.proposed_state_type
            ):
                ctx = await stack.enter_async_context(rule(ctx, *running_transition))
            await ctx.validate_proposed_state()

        assert ctx.response_status == SetStateStatus.REJECT
        assert ctx.validated_state is not None
        assert ctx.validated_state.type == states.StateType.CANCELLED
        assert await lease_storage.read_lease(modern_lease.id) is not None

        limit = await models.concurrency_limits_v2.read_concurrency_limit(
            session=session,
            concurrency_limit_id=limit_id,
        )
        assert limit is not None
        await session.refresh(limit)
        assert limit.active_slots == 2

    async def test_running_to_running_does_not_shorten_concurrent_engine_renewal(
        self,
        session: AsyncSession,
        initialize_orchestration,
        flow: orm_models.Flow,
        monkeypatch: pytest.MonkeyPatch,
    ):
        """An engine renewal racing read_lease() must not be overwritten with a shorter TTL."""
        deployment = await self.create_deployment_with_concurrency_limit(
            session, 1, flow, grace_period=60
        )
        assert deployment.concurrency_limit_id is not None

        lease_storage = get_concurrency_lease_storage()
        lease = await lease_storage.create_lease(
            resource_ids=[deployment.concurrency_limit_id],
            ttl=datetime.timedelta(seconds=75),
            metadata=ConcurrencyLimitLeaseMetadata(
                slots=1,
                holder=ConcurrencyLeaseHolder(type="flow_run", id=str(uuid4())),
            ),
        )

        original_read_lease = lease_storage.read_lease
        original_renew_lease = lease_storage.renew_lease
        engine_renewed = False

        async def read_lease_with_concurrent_engine_renewal(lease_id: UUID):
            nonlocal engine_renewed
            result = await original_read_lease(lease_id)
            if lease_id == lease.id and not engine_renewed:
                engine_renewed = True
                await original_renew_lease(lease_id, datetime.timedelta(seconds=300))
            return result

        monkeypatch.setattr(
            lease_storage,
            "read_lease",
            read_lease_with_concurrent_engine_renewal,
        )

        running_transition = (states.StateType.RUNNING, states.StateType.RUNNING)
        ctx = await initialize_orchestration(
            session,
            "flow",
            *running_transition,
            deployment_id=deployment.id,
            initial_details={"deployment_concurrency_lease_id": lease.id},
            client_version="3.5.0",
        )

        async with contextlib.AsyncExitStack() as stack:
            ctx = await stack.enter_async_context(
                ValidateDeploymentConcurrencyAtRunning(ctx, *running_transition)
            )
            await ctx.validate_proposed_state()

        assert ctx.response_status == SetStateStatus.ACCEPT
        renewed_lease = await original_read_lease(lease.id)
        assert renewed_lease is not None
        assert renewed_lease.expiration - datetime.datetime.now(
            datetime.UTC
        ) >= datetime.timedelta(seconds=290)

    async def test_running_to_running_lost_lease_reuses_retained_slot(
        self,
        session: AsyncSession,
        flow: orm_models.Flow,
    ):
        """Lost lease on RUNNING -> RUNNING reuses the retained SQL slot without double-incrementing."""
        deployment = await self.create_deployment_with_concurrency_limit(
            session, 2, flow
        )
        assert deployment.concurrency_limit_id is not None
        limit_id = deployment.concurrency_limit_id

        flow_run = await models.flow_runs.create_flow_run(
            session=session,
            flow_run=schemas.core.FlowRun(
                flow_id=flow.id,
                deployment_id=deployment.id,
                state=states.Scheduled(),
            ),
        )
        await models.flow_runs.set_flow_run_state(
            session=session,
            flow_run_id=flow_run.id,
            state=states.Pending(),
            flow_policy=CoreFlowPolicy,
            client_version="3.5.0",
        )
        running_result = await models.flow_runs.set_flow_run_state(
            session=session,
            flow_run_id=flow_run.id,
            state=states.Running(),
            flow_policy=CoreFlowPolicy,
            client_version="3.5.0",
        )
        assert running_result.state is not None
        lost_lease_id = (
            running_result.state.state_details.deployment_concurrency_lease_id
        )
        assert lost_lease_id is not None
        await session.commit()

        lease_storage = get_concurrency_lease_storage()
        await lease_storage.revoke_lease(lost_lease_id)

        restarted_result = await models.flow_runs.set_flow_run_state(
            session=session,
            flow_run_id=flow_run.id,
            state=states.Running(),
            flow_policy=CoreFlowPolicy,
            client_version="3.5.0",
        )
        assert restarted_result.status == SetStateStatus.ACCEPT
        assert restarted_result.state is not None
        new_lease_id = (
            restarted_result.state.state_details.deployment_concurrency_lease_id
        )
        assert new_lease_id is not None
        assert new_lease_id != lost_lease_id
        await session.commit()

        limit = await models.concurrency_limits_v2.read_concurrency_limit(
            session=session,
            concurrency_limit_id=limit_id,
        )
        assert limit is not None
        await session.refresh(limit)
        assert limit.active_slots == 1

        completed_result = await models.flow_runs.set_flow_run_state(
            session=session,
            flow_run_id=flow_run.id,
            state=states.Completed(),
            flow_policy=CoreFlowPolicy,
            client_version="3.5.0",
        )
        assert completed_result.status == SetStateStatus.ACCEPT
        await session.commit()
        await session.refresh(limit)
        assert limit.active_slots == 0

    async def test_running_to_running_missing_lease_preserves_slot_when_active_page_shifts(
        self,
        session: AsyncSession,
        initialize_orchestration,
        flow: orm_models.Flow,
        monkeypatch: pytest.MonkeyPatch,
    ):
        """Per-limit holder and SQL run lease lookups survive shifted active-lease pagination."""
        deployment = await self.create_deployment_with_concurrency_limit(
            session, 1, flow
        )
        assert deployment.concurrency_limit_id is not None
        limit_id = deployment.concurrency_limit_id

        lease_storage = get_concurrency_lease_storage()
        unrelated_limit_id = uuid4()
        unrelated_leases = [
            await lease_storage.create_lease(
                resource_ids=[unrelated_limit_id],
                ttl=datetime.timedelta(minutes=5),
                metadata=ConcurrencyLimitLeaseMetadata(slots=1),
            )
            for _ in range(100)
        ]

        replacement_run = await models.flow_runs.create_flow_run(
            session=session,
            flow_run=schemas.core.FlowRun(
                flow_id=flow.id,
                deployment_id=deployment.id,
                state=states.Scheduled(),
            ),
        )
        replacement_pending = await models.flow_runs.set_flow_run_state(
            session=session,
            flow_run_id=replacement_run.id,
            state=states.Pending(),
            flow_policy=CoreFlowPolicy,
            client_version="3.5.0",
        )
        assert replacement_pending.state is not None
        replacement_lease_id = (
            replacement_pending.state.state_details.deployment_concurrency_lease_id
        )
        assert replacement_lease_id is not None
        await session.commit()

        # Simulate a Redis ZSET score renewal shifting `replacement_lease_id`
        # before offset=100 while page 0 only returns the 100 unrelated leases.
        async def shifted_read_active_lease_ids(
            limit: int = 100, offset: int = 0
        ) -> list[UUID]:
            if offset == 0:
                return [lease.id for lease in unrelated_leases[:limit]]
            return []

        monkeypatch.setattr(
            lease_storage, "read_active_lease_ids", shifted_read_active_lease_ids
        )

        reaped_lease_id = uuid4()
        running_transition = (states.StateType.RUNNING, states.StateType.RUNNING)
        ctx = await initialize_orchestration(
            session,
            "flow",
            *running_transition,
            deployment_id=deployment.id,
            initial_details={"deployment_concurrency_lease_id": reaped_lease_id},
            client_version="3.5.0",
        )

        async with contextlib.AsyncExitStack() as stack:
            for rule in CoreFlowPolicy.compile_transition_rules(
                ctx.initial_state_type, ctx.proposed_state_type
            ):
                ctx = await stack.enter_async_context(rule(ctx, *running_transition))
            await ctx.validate_proposed_state()

        assert ctx.response_status == SetStateStatus.REJECT
        assert ctx.validated_state is not None
        assert ctx.validated_state.type == states.StateType.CANCELLED
        assert await lease_storage.read_lease(replacement_lease_id) is not None

        limit = await models.concurrency_limits_v2.read_concurrency_limit(
            session=session,
            concurrency_limit_id=limit_id,
        )
        assert limit is not None
        await session.refresh(limit)
        assert limit.active_slots == 1

    async def test_running_to_running_shared_global_limit_does_not_reuse_unleased_slot(
        self,
        session: AsyncSession,
        flow: orm_models.Flow,
    ):
        """
        Shared global concurrency limits can hold unleased public API slots, so
        RUNNING -> RUNNING must neither reuse nor release another consumer's slot.
        """
        shared_limit = await models.concurrency_limits_v2.create_concurrency_limit(
            session=session,
            concurrency_limit=schemas.core.ConcurrencyLimitV2(
                name=f"shared-gcl-{uuid4()}",
                limit=1,
                active=True,
            ),
        )
        deployment = await models.deployments.create_deployment(
            session=session,
            deployment=schemas.core.Deployment(
                name=f"test-deployment-{uuid4()}",
                flow_id=flow.id,
                concurrency_limit_id=shared_limit.id,
            ),
        )
        flow_run = await models.flow_runs.create_flow_run(
            session=session,
            flow_run=schemas.core.FlowRun(
                flow_id=flow.id,
                deployment_id=deployment.id,
                state=states.Scheduled(),
            ),
        )
        await session.commit()

        pending_result = await models.flow_runs.set_flow_run_state(
            session=session,
            flow_run_id=flow_run.id,
            state=states.Pending(),
            flow_policy=CoreFlowPolicy,
            client_version="3.5.0",
        )
        assert pending_result.status == SetStateStatus.ACCEPT
        assert pending_result.state is not None
        lease_id = pending_result.state.state_details.deployment_concurrency_lease_id
        assert lease_id is not None

        running_result = await models.flow_runs.set_flow_run_state(
            session=session,
            flow_run_id=flow_run.id,
            state=states.Running(),
            flow_policy=CoreFlowPolicy,
            client_version="3.5.0",
        )
        assert running_result.status == SetStateStatus.ACCEPT
        await session.commit()

        # Reap the run's lease and let an unleased caller (e.g. /v2/concurrency_limits/increment)
        # occupy the single slot on the shared global concurrency limit.
        lease_storage = get_concurrency_lease_storage()
        await lease_storage.revoke_lease(lease_id)
        released = await models.concurrency_limits_v2.bulk_decrement_active_slots(
            session=session,
            concurrency_limit_ids=[shared_limit.id],
            slots=1,
        )
        assert released
        acquired = await models.concurrency_limits_v2.bulk_increment_active_slots(
            session=session,
            concurrency_limit_ids=[shared_limit.id],
            slots=1,
        )
        assert acquired
        await session.commit()

        restarted_result = await models.flow_runs.set_flow_run_state(
            session=session,
            flow_run_id=flow_run.id,
            state=states.Running(),
            flow_policy=CoreFlowPolicy,
            client_version="3.5.0",
        )
        assert restarted_result.status == SetStateStatus.REJECT
        assert restarted_result.state is not None
        assert restarted_result.state.type == states.StateType.CANCELLED
        await session.commit()

        await session.refresh(shared_limit)
        assert shared_limit.active_slots == 1

    async def test_running_to_running_missing_lease_skips_unrelated_global_lease_reads(
        self,
        session: AsyncSession,
        initialize_orchestration,
        flow: orm_models.Flow,
        monkeypatch: pytest.MonkeyPatch,
    ):
        """
        Recovery accounting must not scan or read unrelated global/task leases.
        """
        deployment = await self.create_deployment_with_concurrency_limit(
            session, 1, flow
        )
        assert deployment.concurrency_limit_id is not None
        limit_id = deployment.concurrency_limit_id

        lease_storage = get_concurrency_lease_storage()
        unrelated_limit_id = uuid4()
        for _ in range(500):
            await lease_storage.create_lease(
                resource_ids=[unrelated_limit_id],
                ttl=datetime.timedelta(minutes=5),
                metadata=ConcurrencyLimitLeaseMetadata(slots=1),
            )

        replacement_acquired = (
            await models.concurrency_limits_v2.bulk_increment_active_slots(
                session=session,
                concurrency_limit_ids=[limit_id],
                slots=1,
            )
        )
        assert replacement_acquired
        await session.commit()
        replacement_lease = await lease_storage.create_lease(
            resource_ids=[limit_id],
            ttl=datetime.timedelta(minutes=5),
            metadata=ConcurrencyLimitLeaseMetadata(slots=1),
        )

        async def forbid_global_scan(*args, **kwargs):
            raise AssertionError("Global lease scan should not be called")

        original_read_lease = lease_storage.read_lease

        async def forbid_unrelated_read_lease(lease_id: UUID):
            if lease_id != replacement_lease.id:
                lease = await original_read_lease(lease_id)
                if lease is not None and limit_id not in lease.resource_ids:
                    raise AssertionError(f"Read unrelated lease {lease_id}")
            return await original_read_lease(lease_id)

        monkeypatch.setattr(lease_storage, "read_active_lease_ids", forbid_global_scan)
        monkeypatch.setattr(lease_storage, "read_expired_lease_ids", forbid_global_scan)
        monkeypatch.setattr(lease_storage, "read_lease", forbid_unrelated_read_lease)

        reaped_lease_id = uuid4()
        running_transition = (states.StateType.RUNNING, states.StateType.RUNNING)
        ctx = await initialize_orchestration(
            session,
            "flow",
            *running_transition,
            deployment_id=deployment.id,
            initial_details={"deployment_concurrency_lease_id": reaped_lease_id},
            client_version="3.5.0",
        )

        async with contextlib.AsyncExitStack() as stack:
            for rule in CoreFlowPolicy.compile_transition_rules(
                ctx.initial_state_type, ctx.proposed_state_type
            ):
                ctx = await stack.enter_async_context(rule(ctx, *running_transition))
            await ctx.validate_proposed_state()

        assert ctx.response_status == SetStateStatus.REJECT
        assert ctx.validated_state is not None
        assert ctx.validated_state.type == states.StateType.CANCELLED
        assert await original_read_lease(replacement_lease.id) is not None

        limit = await models.concurrency_limits_v2.read_concurrency_limit(
            session=session,
            concurrency_limit_id=limit_id,
        )
        assert limit is not None
        await session.refresh(limit)
        assert limit.active_slots == 1

    async def test_count_accounted_slots_batches_sql_leases_when_read_leases_supported(
        self,
        session: AsyncSession,
        flow: orm_models.Flow,
        monkeypatch: pytest.MonkeyPatch,
    ):
        """
        Backends without `read_leases_for_limit` batch SQL lease lookups via `read_leases`.
        """
        from prefect.server.orchestration.core_policy import _count_accounted_slots

        deployment = await self.create_deployment_with_concurrency_limit(
            session, 2, flow
        )
        assert deployment.concurrency_limit_id is not None
        limit_id = deployment.concurrency_limit_id

        flow_run = await models.flow_runs.create_flow_run(
            session=session,
            flow_run=schemas.core.FlowRun(
                flow_id=flow.id,
                deployment_id=deployment.id,
                state=states.Scheduled(),
            ),
        )
        pending = await models.flow_runs.set_flow_run_state(
            session=session,
            flow_run_id=flow_run.id,
            state=states.Pending(),
            flow_policy=CoreFlowPolicy,
            client_version="3.5.0",
        )
        assert pending.state is not None
        sql_lease_id = pending.state.state_details.deployment_concurrency_lease_id
        assert sql_lease_id is not None
        await session.commit()

        real_storage = get_concurrency_lease_storage()
        batch_calls: list[list[UUID]] = []

        class BatchOnlyStorage:
            async def list_holders_for_limit(self, limit_id: UUID):
                return await real_storage.list_holders_for_limit(limit_id=limit_id)

            async def read_leases(self, lease_ids):
                ids = list(lease_ids)
                batch_calls.append(ids)
                leases = []
                for lid in ids:
                    lease = await real_storage.read_lease(lid)
                    if lease is not None:
                        leases.append(lease)
                return leases

            async def read_lease(self, lease_id: UUID):
                raise AssertionError("Serial read_lease should not be called")

        monkeypatch.setattr(
            "prefect.server.orchestration.core_policy.get_concurrency_lease_storage",
            lambda: BatchOnlyStorage(),
        )

        accounted = await _count_accounted_slots(
            session=session,
            limit_id=limit_id,
            excluded_run_id=uuid4(),
        )
        assert accounted == 1
        assert batch_calls == [[sql_lease_id]]

    async def test_old_client_lease_removal_locks_concurrency_limit_before_revoking(
        self,
        session: AsyncSession,
        initialize_orchestration,
        flow: orm_models.Flow,
        monkeypatch: pytest.MonkeyPatch,
    ):
        """
        Legacy lease removal must lock the ConcurrencyLimitV2 row before revoking
        the external lease so concurrent retained-slot accounting observes the
        committed NULL marker on PostgreSQL.
        """
        deployment = await self.create_deployment_with_concurrency_limit(
            session, 1, flow
        )
        assert deployment.concurrency_limit_id is not None
        limit_id = deployment.concurrency_limit_id

        lease_storage = get_concurrency_lease_storage()
        legacy_lease = await lease_storage.create_lease(
            resource_ids=[limit_id],
            ttl=datetime.timedelta(seconds=60),
            metadata=ConcurrencyLimitLeaseMetadata(slots=1),
        )

        running_transition = (states.StateType.PENDING, states.StateType.RUNNING)
        ctx = await initialize_orchestration(
            session,
            "flow",
            *running_transition,
            deployment_id=deployment.id,
            initial_details={"deployment_concurrency_lease_id": legacy_lease.id},
            client_version="3.4.10",
        )

        events: list[str] = []
        original_execute = session.execute
        original_revoke = lease_storage.revoke_lease

        async def traced_execute(statement, *args, **kwargs):
            sql_text = str(statement)
            if "concurrency_limit_v2" in sql_text and "FOR UPDATE" in sql_text:
                events.append("lock_limit")
            return await original_execute(statement, *args, **kwargs)

        async def traced_revoke(lease_id: UUID):
            if lease_id == legacy_lease.id:
                events.append("revoke_lease")
            return await original_revoke(lease_id=lease_id)

        monkeypatch.setattr(session, "execute", traced_execute)
        monkeypatch.setattr(lease_storage, "revoke_lease", traced_revoke)

        async with contextlib.AsyncExitStack() as stack:
            for rule in CoreFlowPolicy.compile_transition_rules(
                ctx.initial_state_type, ctx.proposed_state_type
            ):
                ctx = await stack.enter_async_context(rule(ctx, *running_transition))
            await ctx.validate_proposed_state()

        assert ctx.response_status == SetStateStatus.ACCEPT
        assert events == ["lock_limit", "revoke_lease"]
        assert await lease_storage.read_lease(legacy_lease.id) is None

    async def test_running_to_running_reuses_retained_slot_while_paused_lease_revocation_pending(
        self,
        db: PrefectDBInterface,
        flow: orm_models.Flow,
        monkeypatch: pytest.MonkeyPatch,
    ):
        """
        If a paused run releases its SQL slot via `_release_concurrency_lease_on_commit`
        and commits before its deferred `revoke_lease` task finishes, concurrent
        `RUNNING -> RUNNING` recovery for another run whose lease was lost must
        exclude the released lease and reuse its own retained SQL slot instead of
        incrementing `active_slots` again.
        """
        async with db.session_context(begin_transaction=True) as setup_session:
            deployment = await self.create_deployment_with_concurrency_limit(
                setup_session, 2, flow
            )
            assert deployment.concurrency_limit_id is not None
            limit_id = deployment.concurrency_limit_id

            run_a = await models.flow_runs.create_flow_run(
                session=setup_session,
                flow_run=schemas.core.FlowRun(
                    flow_id=flow.id,
                    deployment_id=deployment.id,
                    state=states.Scheduled(),
                ),
            )
            run_b = await models.flow_runs.create_flow_run(
                session=setup_session,
                flow_run=schemas.core.FlowRun(
                    flow_id=flow.id,
                    deployment_id=deployment.id,
                    state=states.Scheduled(),
                ),
            )

            for run in (run_a, run_b):
                pending = await models.flow_runs.set_flow_run_state(
                    session=setup_session,
                    flow_run_id=run.id,
                    state=states.Pending(),
                    flow_policy=CoreFlowPolicy,
                    client_version="3.5.0",
                )
                assert pending.status == SetStateStatus.ACCEPT
                running = await models.flow_runs.set_flow_run_state(
                    session=setup_session,
                    flow_run_id=run.id,
                    state=states.Running(),
                    flow_policy=CoreFlowPolicy,
                    client_version="3.5.0",
                )
                assert running.status == SetStateStatus.ACCEPT

            paused_a = await models.flow_runs.set_flow_run_state(
                session=setup_session,
                flow_run_id=run_a.id,
                state=states.Paused(reschedule=False),
                flow_policy=CoreFlowPolicy,
                client_version="3.5.0",
            )
            assert paused_a.status == SetStateStatus.ACCEPT
            assert paused_a.state is not None
            lease_a_id = paused_a.state.state_details.deployment_concurrency_lease_id
            assert lease_a_id is not None

            refreshed_b = await models.flow_runs.read_flow_run(
                session=setup_session, flow_run_id=run_b.id
            )
            assert refreshed_b is not None and refreshed_b.state is not None
            lease_b_id = refreshed_b.state.state_details.deployment_concurrency_lease_id
            assert lease_b_id is not None

        lease_storage = get_concurrency_lease_storage()
        await lease_storage.revoke_lease(lease_b_id)

        original_revoke = lease_storage.revoke_lease

        async def slow_revoke(lease_id: UUID):
            if lease_id == lease_a_id:
                await asyncio.sleep(0.05)
            return await original_revoke(lease_id=lease_id)

        monkeypatch.setattr(lease_storage, "revoke_lease", slow_revoke)

        # Run A leaves its blocking pause (e.g. pause timeout), committing the SQL
        # decrement while `lease_a_id` revocation is still pending asynchronously.
        async with db.session_context(
            begin_transaction=True, with_for_update=True
        ) as exit_session:
            failed_a = await models.flow_runs.set_flow_run_state(
                session=exit_session,
                flow_run_id=run_a.id,
                state=states.Failed(message="The flow was paused and never resumed."),
                force=True,
            )
            assert failed_a.status == SetStateStatus.ACCEPT

        assert await lease_storage.read_lease(lease_a_id) is not None

        # Run B restarts / recovers via RUNNING -> RUNNING while A's deferred
        # lease revocation has not yet finished.
        async with db.session_context(
            begin_transaction=True, with_for_update=True
        ) as recovery_session:
            recovered_b = await models.flow_runs.set_flow_run_state(
                session=recovery_session,
                flow_run_id=run_b.id,
                state=states.Running(),
                flow_policy=CoreFlowPolicy,
                client_version="3.5.0",
            )
            assert recovered_b.status == SetStateStatus.ACCEPT
            limit = await models.concurrency_limits_v2.read_concurrency_limit(
                session=recovery_session, concurrency_limit_id=limit_id
            )
            assert limit is not None
            assert limit.active_slots == 1

        # Completing Run B releases its slot cleanly back to 0.
        async with db.session_context(
            begin_transaction=True, with_for_update=True
        ) as finish_session:
            completed_b = await models.flow_runs.set_flow_run_state(
                session=finish_session,
                flow_run_id=run_b.id,
                state=states.Completed(),
                flow_policy=CoreFlowPolicy,
                client_version="3.5.0",
            )
            assert completed_b.status == SetStateStatus.ACCEPT
            limit = await models.concurrency_limits_v2.read_concurrency_limit(
                session=finish_session, concurrency_limit_id=limit_id
            )
            assert limit is not None
            assert limit.active_slots == 0

    async def test_count_accounted_slots_excludes_committed_unrevoked_leases(
        self,
        session: AsyncSession,
        flow: orm_models.Flow,
    ):
        """
        Leases queued in `_release_concurrency_lease_on_commit` (either uncommitted
        in the current session or committed and awaiting asynchronous revocation)
        must be excluded from `_count_accounted_slots` even if still present in
        lease storage.
        """
        from prefect.server.orchestration.core_policy import (
            _COMMITTED_UNREVOKED_LEASES,
            _count_accounted_slots,
            _release_concurrency_lease_on_commit,
        )

        deployment = await self.create_deployment_with_concurrency_limit(
            session, 2, flow
        )
        assert deployment.concurrency_limit_id is not None
        limit_id = deployment.concurrency_limit_id

        await models.concurrency_limits_v2.bulk_increment_active_slots(
            session=session, concurrency_limit_ids=[limit_id], slots=2
        )
        lease_storage = get_concurrency_lease_storage()
        released_lease = await lease_storage.create_lease(
            resource_ids=[limit_id],
            ttl=datetime.timedelta(minutes=5),
            metadata=ConcurrencyLimitLeaseMetadata(slots=1),
        )
        active_lease = await lease_storage.create_lease(
            resource_ids=[limit_id],
            ttl=datetime.timedelta(minutes=5),
            metadata=ConcurrencyLimitLeaseMetadata(slots=1),
        )

        assert (
            await _count_accounted_slots(
                session=session, limit_id=limit_id, excluded_run_id=uuid4()
            )
            == 2
        )

        await _release_concurrency_lease_on_commit(
            session=session, lease_id=released_lease.id
        )
        assert (
            await _count_accounted_slots(
                session=session, limit_id=limit_id, excluded_run_id=uuid4()
            )
            == 1
        )

        # Simulate a committed lease whose background revocation has not completed.
        _COMMITTED_UNREVOKED_LEASES[active_lease.id] = (
            _COMMITTED_UNREVOKED_LEASES.get(active_lease.id, 0) + 1
        )
        try:
            assert (
                await _count_accounted_slots(
                    session=session, limit_id=limit_id, excluded_run_id=uuid4()
                )
                == 0
            )
        finally:
            remaining = _COMMITTED_UNREVOKED_LEASES.get(active_lease.id, 0) - 1
            if remaining > 0:
                _COMMITTED_UNREVOKED_LEASES[active_lease.id] = remaining
            else:
                _COMMITTED_UNREVOKED_LEASES.pop(active_lease.id, None)

    async def test_cancelled_recovery_does_not_cancel_pending_lease_revocation(
        self,
        db: PrefectDBInterface,
        flow: orm_models.Flow,
        monkeypatch: pytest.MonkeyPatch,
    ):
        """
        Cancelling a transition while `_drain_pending_lease_revocations` awaits
        in-flight post-commit lease revocations must not cancel those revocation
        tasks; otherwise the lease remains in storage after its SQL slot was
        released and can later trigger a duplicate SQL decrement on expiry.
        """
        from prefect.server.orchestration.core_policy import (
            _PENDING_REVOCATION_TASKS,
            _count_accounted_slots,
        )

        async with db.session_context(
            begin_transaction=True, with_for_update=True
        ) as setup_session:
            deployment = await self.create_deployment_with_concurrency_limit(
                setup_session, 1, flow
            )
            assert deployment.concurrency_limit_id is not None
            limit_id = deployment.concurrency_limit_id

            run_a = await models.flow_runs.create_flow_run(
                session=setup_session,
                flow_run=schemas.core.FlowRun(
                    flow_id=flow.id,
                    deployment_id=deployment.id,
                    state=states.Scheduled(),
                ),
            )
            pending = await models.flow_runs.set_flow_run_state(
                session=setup_session,
                flow_run_id=run_a.id,
                state=states.Pending(),
                flow_policy=CoreFlowPolicy,
                client_version="3.5.0",
            )
            assert pending.status == SetStateStatus.ACCEPT
            running = await models.flow_runs.set_flow_run_state(
                session=setup_session,
                flow_run_id=run_a.id,
                state=states.Running(),
                flow_policy=CoreFlowPolicy,
                client_version="3.5.0",
            )
            assert running.status == SetStateStatus.ACCEPT
            paused = await models.flow_runs.set_flow_run_state(
                session=setup_session,
                flow_run_id=run_a.id,
                state=states.Paused(reschedule=False),
                flow_policy=CoreFlowPolicy,
                client_version="3.5.0",
            )
            assert paused.status == SetStateStatus.ACCEPT
            assert paused.state is not None
            lease_a_id = paused.state.state_details.deployment_concurrency_lease_id
            assert lease_a_id is not None

        lease_storage = get_concurrency_lease_storage()
        original_revoke = lease_storage.revoke_lease
        revoke_started = asyncio.Event()
        allow_revoke_finish = asyncio.Event()

        async def gated_revoke(lease_id: UUID):
            if lease_id == lease_a_id:
                revoke_started.set()
                await allow_revoke_finish.wait()
            return await original_revoke(lease_id=lease_id)

        monkeypatch.setattr(lease_storage, "revoke_lease", gated_revoke)

        async with db.session_context(
            begin_transaction=True, with_for_update=True
        ) as exit_session:
            failed_a = await models.flow_runs.set_flow_run_state(
                session=exit_session,
                flow_run_id=run_a.id,
                state=states.Failed(message="The flow was paused and never resumed."),
                force=True,
            )
            assert failed_a.status == SetStateStatus.ACCEPT

        await asyncio.wait_for(revoke_started.wait(), timeout=2.0)
        pending_tasks = list(_PENDING_REVOCATION_TASKS.keys())
        assert pending_tasks

        async def run_count() -> int:
            async with db.session_context(begin_transaction=False) as read_session:
                return await _count_accounted_slots(
                    session=read_session, limit_id=limit_id, excluded_run_id=uuid4()
                )

        caller_task = asyncio.create_task(run_count())
        await asyncio.sleep(0)
        caller_task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await caller_task

        allow_revoke_finish.set()
        await asyncio.wait_for(asyncio.gather(*pending_tasks), timeout=2.0)
        assert await lease_storage.read_lease(lease_a_id) is None

    async def test_drain_pending_lease_revocations_ignores_unrelated_limits_and_is_bounded(
        self,
    ):
        """
        `_drain_pending_lease_revocations(limit_id)` must ignore pending
        revocations for unrelated limits and wait only on a bounded snapshot
        rather than spinning if new tasks arrive.
        """
        from prefect.server.orchestration.core_policy import (
            _PENDING_REVOCATION_TASKS,
            _drain_pending_lease_revocations,
        )

        target_limit_id = uuid4()
        unrelated_limit_id = uuid4()
        unblock_unrelated = asyncio.Event()
        unblock_snapshot = asyncio.Event()
        unblock_followup = asyncio.Event()
        followup_task: asyncio.Task[None] | None = None

        async def wait_event(ev: asyncio.Event) -> None:
            await ev.wait()

        async def spawn_followup_after_snapshot() -> None:
            nonlocal followup_task
            await unblock_snapshot.wait()
            followup_task = asyncio.create_task(wait_event(unblock_followup))
            _PENDING_REVOCATION_TASKS[followup_task] = frozenset({target_limit_id})

        unrelated_task = asyncio.create_task(wait_event(unblock_unrelated))
        snapshot_task = asyncio.create_task(spawn_followup_after_snapshot())
        _PENDING_REVOCATION_TASKS[unrelated_task] = frozenset({unrelated_limit_id})
        _PENDING_REVOCATION_TASKS[snapshot_task] = frozenset({target_limit_id})

        try:
            # Let `snapshot_task` suspend on `unblock_snapshot` and `drain_task`
            # capture its snapshot before `followup_task` is registered.
            drain_task = asyncio.create_task(
                _drain_pending_lease_revocations(target_limit_id)
            )
            await asyncio.sleep(0)
            unblock_snapshot.set()
            await asyncio.wait_for(drain_task, timeout=1.0)
            assert not unrelated_task.done()
            assert snapshot_task.done()
            assert followup_task is not None and not followup_task.done()
        finally:
            unblock_unrelated.set()
            unblock_snapshot.set()
            unblock_followup.set()
            tasks_to_clean = [unrelated_task, snapshot_task]
            if followup_task is not None:
                tasks_to_clean.append(followup_task)
            for t in tasks_to_clean:
                _PENDING_REVOCATION_TASKS.pop(t, None)
            await asyncio.gather(*tasks_to_clean, return_exceptions=True)

    async def test_running_to_running_ignores_unleased_run_started_before_limit_enabled(
        self,
        db: PrefectDBInterface,
        flow: orm_models.Flow,
    ):
        """
        A run already RUNNING before a deployment concurrency limit was enabled
        never acquired a slot and must not block retained-slot recovery for a
        later run whose lease was lost.
        """
        async with db.session_context(begin_transaction=True) as setup_session:
            deployment = await models.deployments.create_deployment(
                session=setup_session,
                deployment=schemas.core.Deployment(
                    name=f"test-deployment-{uuid4()}",
                    flow_id=flow.id,
                ),
            )
            run_a = await models.flow_runs.create_flow_run(
                session=setup_session,
                flow_run=schemas.core.FlowRun(
                    flow_id=flow.id,
                    deployment_id=deployment.id,
                    state=states.Scheduled(),
                ),
            )
            assert (
                await models.flow_runs.set_flow_run_state(
                    session=setup_session,
                    flow_run_id=run_a.id,
                    state=states.Pending(),
                    flow_policy=CoreFlowPolicy,
                    client_version="3.5.0",
                )
            ).status == SetStateStatus.ACCEPT
            assert (
                await models.flow_runs.set_flow_run_state(
                    session=setup_session,
                    flow_run_id=run_a.id,
                    state=states.Running(),
                    flow_policy=CoreFlowPolicy,
                    client_version="3.5.0",
                )
            ).status == SetStateStatus.ACCEPT

            # Enable concurrency_limit=1 while Run A is already RUNNING.
            await models.deployments.update_deployment(
                session=setup_session,
                deployment_id=deployment.id,
                deployment=schemas.actions.DeploymentUpdate(concurrency_limit=1),
            )
            await setup_session.flush()
            await setup_session.refresh(deployment)
            assert deployment.concurrency_limit_id is not None
            limit_id = deployment.concurrency_limit_id

            run_b = await models.flow_runs.create_flow_run(
                session=setup_session,
                flow_run=schemas.core.FlowRun(
                    flow_id=flow.id,
                    deployment_id=deployment.id,
                    state=states.Scheduled(),
                ),
            )
            pending_b = await models.flow_runs.set_flow_run_state(
                session=setup_session,
                flow_run_id=run_b.id,
                state=states.Pending(),
                flow_policy=CoreFlowPolicy,
                client_version="3.5.0",
            )
            assert pending_b.status == SetStateStatus.ACCEPT
            assert pending_b.state is not None
            lease_b_id = pending_b.state.state_details.deployment_concurrency_lease_id
            assert lease_b_id is not None
            assert (
                await models.flow_runs.set_flow_run_state(
                    session=setup_session,
                    flow_run_id=run_b.id,
                    state=states.Running(),
                    flow_policy=CoreFlowPolicy,
                    client_version="3.5.0",
                )
            ).status == SetStateStatus.ACCEPT

        lease_storage = get_concurrency_lease_storage()
        await lease_storage.revoke_lease(lease_b_id)

        async with db.session_context(
            begin_transaction=True, with_for_update=True
        ) as recovery_session:
            recovered_b = await models.flow_runs.set_flow_run_state(
                session=recovery_session,
                flow_run_id=run_b.id,
                state=states.Running(),
                flow_policy=CoreFlowPolicy,
                client_version="3.5.0",
            )
            assert recovered_b.status == SetStateStatus.ACCEPT
            limit = await models.concurrency_limits_v2.read_concurrency_limit(
                session=recovery_session,
                concurrency_limit_id=limit_id,
            )
            assert limit is not None
            assert limit.active_slots == 1

        async with db.session_context(
            begin_transaction=True, with_for_update=True
        ) as finish_session:
            completed_b = await models.flow_runs.set_flow_run_state(
                session=finish_session,
                flow_run_id=run_b.id,
                state=states.Completed(),
                flow_policy=CoreFlowPolicy,
                client_version="3.5.0",
            )
            assert completed_b.status == SetStateStatus.ACCEPT
            limit = await models.concurrency_limits_v2.read_concurrency_limit(
                session=finish_session,
                concurrency_limit_id=limit_id,
            )
            assert limit is not None
            assert limit.active_slots == 0
