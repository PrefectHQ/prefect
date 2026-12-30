import pytest

from prefect.server import models, schemas

pytestmark = pytest.mark.clear_db


class TestCreateFlow:
    async def test_create_flow_does_not_upsert(self, session):
        # create a flow
        flow_1 = await models.flows.create_flow(
            session=session, flow=schemas.core.Flow(name="my-flow", tags=["green"])
        )

        # try to create the same flow with tags
        flow_2 = await models.flows.create_flow(
            session=session, flow=schemas.core.Flow(name="my-flow", tags=["blue"])
        )
        assert flow_1.tags == flow_2.tags
        assert flow_1.name == flow_2.name
        assert flow_1.id == flow_2.id


class TestReadFlows:
    async def test_read_flows_filters_by_tags(self, session):
        flow_1 = await models.flows.create_flow(
            session=session,
            flow=schemas.core.Flow(name="my-flow-1", tags=["db", "blue"]),
        )
        flow_2 = await models.flows.create_flow(
            session=session, flow=schemas.core.Flow(name="my-flow-2", tags=["db"])
        )
        flow_3 = await models.flows.create_flow(
            session=session, flow=schemas.core.Flow(name="my-flow-3")
        )

        # exact tag match
        result = await models.flows.read_flows(
            session=session,
            flow_filter=schemas.filters.FlowFilter(
                tags=schemas.filters.FlowFilterTags(all_=["db", "blue"])
            ),
        )
        assert {res.id for res in result} == {flow_1.id}

        # subset of tags match
        result = await models.flows.read_flows(
            session=session,
            flow_filter=schemas.filters.FlowFilter(
                tags=schemas.filters.FlowFilterTags(all_=["db"])
            ),
        )
        assert {res.id for res in result} == {flow_1.id, flow_2.id}

        # is_null_
        result = await models.flows.read_flows(
            session=session,
            flow_filter=schemas.filters.FlowFilter(
                tags=schemas.filters.FlowFilterTags(is_null_=True)
            ),
        )
        assert {res.id for res in result} == {flow_3.id}
        result = await models.flows.read_flows(
            session=session,
            flow_filter=schemas.filters.FlowFilter(
                tags=schemas.filters.FlowFilterTags(is_null_=False)
            ),
        )
        assert {res.id for res in result} == {flow_1.id, flow_2.id}

    async def test_flows_filters_by_name_any(self, session):
        flow_1 = await models.flows.create_flow(
            session=session,
            flow=schemas.core.Flow(name="my-flow-1", tags=["db", "blue"]),
        )
        flow_2 = await models.flows.create_flow(
            session=session, flow=schemas.core.Flow(name="my-flow-2", tags=["db"])
        )
        flow_3 = await models.flows.create_flow(
            session=session, flow=schemas.core.Flow(name="my-flow-3")
        )

        # filter based on flow names
        result = await models.flows.read_flows(
            session=session,
            flow_filter=schemas.filters.FlowFilter(
                name=schemas.filters.FlowFilterName(any_=["my-flow-1"])
            ),
        )
        assert {res.id for res in result} == {flow_1.id}

        result = await models.flows.read_flows(
            session=session,
            flow_filter=schemas.filters.FlowFilter(
                name=schemas.filters.FlowFilterName(any_=["my-flow-2", "my-flow-3"])
            ),
        )
        assert {res.id for res in result} == {flow_2.id, flow_3.id}

    async def test_read_flows_filters_by_ids_any(self, session):
        flow_1 = await models.flows.create_flow(
            session=session,
            flow=schemas.core.Flow(name="my-flow-1", tags=["db", "blue"]),
        )
        flow_2 = await models.flows.create_flow(
            session=session, flow=schemas.core.Flow(name="my-flow-2", tags=["db"])
        )
        await models.flows.create_flow(
            session=session, flow=schemas.core.Flow(name="my-flow-3")
        )

        # filter based on flow ids
        result = await models.flows.read_flows(
            session=session,
            flow_filter=schemas.filters.FlowFilter(
                id=schemas.filters.FlowFilterId(any_=[flow_1.id])
            ),
        )
        assert {res.id for res in result} == {flow_1.id}

        result = await models.flows.read_flows(
            session=session,
            flow_filter=schemas.filters.FlowFilter(
                id=schemas.filters.FlowFilterId(any_=[flow_1.id, flow_2.id])
            ),
        )
        assert {res.id for res in result} == {flow_1.id, flow_2.id}
