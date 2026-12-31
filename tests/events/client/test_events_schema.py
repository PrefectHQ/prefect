import json
from datetime import datetime, timedelta, timezone
from uuid import UUID, uuid4

import pytest

from prefect.events import Event, RelatedResource, Resource
from prefect.types import DateTime
from prefect.types._datetime import now


def test_client_events_generate_an_id_by_default():
    event1 = Event(event="hello", resource={"prefect.resource.id": "hello"})
    event2 = Event(event="hello", resource={"prefect.resource.id": "hello"})
    assert isinstance(event1.id, UUID)
    assert isinstance(event2.id, UUID)
    assert event1.id != event2.id


def test_client_events_generate_occurred_by_default(start_of_test: DateTime):
    event = Event(event="hello", resource={"prefect.resource.id": "hello"})
    assert start_of_test <= event.occurred <= now("UTC")


def test_client_events_coerce_naive_occurred_to_utc():
    """Regression for #21949: on Python >= 3.13, `Event.occurred` is aliased to a
    bare `datetime.datetime` (no pendulum coercion), so a naive datetime would
    pass validation and later be silently dropped by the server's SQL bind
    layer (`Timestamps must have a timezone.`). The `DateTime` type alias must
    coerce naive datetimes to UTC during Pydantic validation so the event
    reaches the server."""
    naive = datetime(2026, 5, 14, 12, 0, 0)
    assert naive.tzinfo is None

    event = Event(
        event="hello", resource={"prefect.resource.id": "hello"}, occurred=naive
    )

    assert event.occurred.tzinfo is not None
    assert event.occurred.utcoffset().total_seconds() == 0
    # The wall-clock fields are preserved (assumed UTC, not converted from local).
    assert (event.occurred.year, event.occurred.month, event.occurred.day) == (
        2026,
        5,
        14,
    )
    assert (event.occurred.hour, event.occurred.minute, event.occurred.second) == (
        12,
        0,
        0,
    )


def test_client_events_preserve_aware_occurred():
    """A tz-aware `occurred` value must be preserved as-is (no UTC conversion)."""
    eastern = timezone(timedelta(hours=-5))
    aware = datetime(2026, 5, 14, 12, 0, 0, tzinfo=eastern)

    event = Event(
        event="hello", resource={"prefect.resource.id": "hello"}, occurred=aware
    )

    assert event.occurred.utcoffset() == aware.utcoffset()
    assert event.occurred.hour == 12


def test_client_events_may_have_empty_related_resources():
    event = Event(
        occurred=now("UTC"),
        event="hello",
        resource={"prefect.resource.id": "hello"},
        id=uuid4(),
    )
    assert event.related == []


def test_client_event_resources_have_correct_types():
    event = Event(
        occurred=now("UTC"),
        event="hello",
        resource={"prefect.resource.id": "hello"},
        related=[
            {"prefect.resource.id": "related-1", "prefect.resource.role": "role-1"},
        ],
        id=uuid4(),
    )
    assert isinstance(event.resource, Resource)
    assert isinstance(event.related[0], Resource)
    assert isinstance(event.related[0], RelatedResource)


def test_client_events_may_have_multiple_related_resources():
    event = Event(
        occurred=now("UTC"),
        event="hello",
        resource={"prefect.resource.id": "hello"},
        related=[
            {"prefect.resource.id": "related-1", "prefect.resource.role": "role-1"},
            {"prefect.resource.id": "related-2", "prefect.resource.role": "role-1"},
            {"prefect.resource.id": "related-3", "prefect.resource.role": "role-2"},
        ],
        id=uuid4(),
    )
    assert event.related[0].id == "related-1"
    assert event.related[0].role == "role-1"
    assert event.related[1].id == "related-2"
    assert event.related[1].role == "role-1"
    assert event.related[2].id == "related-3"
    assert event.related[2].role == "role-2"


def test_json_representation():
    event = Event(
        occurred=DateTime(2021, 2, 3, 4, 5, 6, 7, tzinfo=timezone.utc),
        event="hello",
        resource={"prefect.resource.id": "hello"},
        related=[
            {"prefect.resource.id": "related-1", "prefect.resource.role": "role-1"},
            {"prefect.resource.id": "related-2", "prefect.resource.role": "role-1"},
            {"prefect.resource.id": "related-3", "prefect.resource.role": "role-2"},
        ],
        payload={"hello": "world"},
        id=uuid4(),
        follows=uuid4(),
    )

    jsonified = json.loads(event.model_dump_json())

    assert jsonified == {
        "occurred": "2021-02-03T04:05:06.000007Z",
        "event": "hello",
        "resource": {"prefect.resource.id": "hello"},
        "related": [
            {"prefect.resource.id": "related-1", "prefect.resource.role": "role-1"},
            {"prefect.resource.id": "related-2", "prefect.resource.role": "role-1"},
            {"prefect.resource.id": "related-3", "prefect.resource.role": "role-2"},
        ],
        "payload": {"hello": "world"},
        "id": str(event.id),
        "follows": str(event.follows),
    }


def test_client_event_involved_resources():
    event = Event(
        occurred=now("UTC"),
        event="hello",
        resource={"prefect.resource.id": "hello"},
        related=[
            {"prefect.resource.id": "related-1", "prefect.resource.role": "role-1"},
        ],
        id=uuid4(),
    )

    assert [resource.id for resource in event.involved_resources] == [
        "hello",
        "related-1",
    ]


def test_client_events_may_have_a_name_label():
    event = Event(
        occurred=now("UTC"),
        event="hello",
        resource={"prefect.resource.id": "hello", "prefect.resource.name": "Hello!"},
        related=[
            {
                "prefect.resource.id": "related-1",
                "prefect.resource.role": "role-1",
                "prefect.resource.name": "Related 1",
            },
            {
                "prefect.resource.id": "related-2",
                "prefect.resource.role": "role-1",
                "prefect.resource.name": "Related 2",
            },
            {
                "prefect.resource.id": "related-3",
                "prefect.resource.role": "role-2",
                # deliberately lacks a name
            },
        ],
        id=uuid4(),
    )
    assert event.resource.name == "Hello!"
    assert [related.name for related in event.related] == [
        "Related 1",
        "Related 2",
        None,
    ]


@pytest.fixture
def example_event() -> Event:
    return Event(
        occurred=now("UTC"),
        event="hello",
        resource={
            "prefect.resource.id": "hello",
            "name": "Hello!",
            "related:psychout:name": "Psych!",
        },
        related=[
            {
                "prefect.resource.id": "related-1",
                "prefect.resource.role": "role-1",
                "name": "Related 1",
            },
            {
                "prefect.resource.id": "related-2",
                "prefect.resource.role": "role-1",
                "name": "Related 2",
            },
            {
                "prefect.resource.id": "related-3",
                "prefect.resource.role": "role-2",
                "name": "Related 3",
            },
        ],
        id=uuid4(),
    )


def test_finding_resource_label_top_level(example_event: Event):
    assert example_event.find_resource_label("name") == "Hello!"


def test_finding_resource_label_first_related(example_event: Event):
    assert example_event.find_resource_label("related:role-1:name") == "Related 1"


def test_finding_resource_label_other_related(example_event: Event):
    assert example_event.find_resource_label("related:role-2:name") == "Related 3"


def test_finding_resource_label_fallsback_to_resource(example_event: Event):
    assert example_event.find_resource_label("related:psychout:name") == "Psych!"


def test_finding_resource_label_with_colon_in_label():
    event = Event(
        occurred=now("UTC"),
        event="hello",
        resource={"prefect.resource.id": "hello"},
        related=[
            {
                "prefect.resource.id": "related-1",
                "prefect.resource.role": "flow",
                "aws:account": "123456789012",
                "k8s:pod:name": "worker-1",
            },
        ],
        id=uuid4(),
    )
    assert event.find_resource_label("related:flow:aws:account") == "123456789012"
    assert event.find_resource_label("related:flow:k8s:pod:name") == "worker-1"


def test_finding_resource_label_with_colon_in_role():
    event = Event(
        occurred=now("UTC"),
        event="hello",
        resource={"prefect.resource.id": "hello"},
        related=[
            {
                "prefect.resource.id": "related-1",
                "prefect.resource.role": "aws:ecs",
                "name": "my-service",
                "aws:region": "us-east-1",
            },
        ],
        id=uuid4(),
    )
    assert event.find_resource_label("related:aws:ecs:name") == "my-service"
    assert event.find_resource_label("related:aws:ecs:aws:region") == "us-east-1"


def test_finding_resource_label_prefers_most_specific_role():
    event = Event(
        occurred=now("UTC"),
        event="hello",
        resource={"prefect.resource.id": "hello"},
        related=[
            {
                "prefect.resource.id": "related-1",
                "prefect.resource.role": "aws",
            },
            {
                "prefect.resource.id": "related-2",
                "prefect.resource.role": "aws:ecs",
                "name": "my-service",
            },
        ],
        id=uuid4(),
    )
    assert event.find_resource_label("related:aws:ecs:name") == "my-service"


def test_finding_resource_label_prefers_most_specific_role_when_both_have_label():
    event = Event(
        occurred=now("UTC"),
        event="hello",
        resource={"prefect.resource.id": "hello"},
        related=[
            {
                "prefect.resource.id": "related-1",
                "prefect.resource.role": "aws",
                "ecs:name": "from-aws",
            },
            {
                "prefect.resource.id": "related-2",
                "prefect.resource.role": "aws:ecs",
                "name": "from-ecs",
            },
            {
                "prefect.resource.id": "related-3",
                "prefect.resource.role": "aws:ecs",
                "name": "from-second-ecs",
            },
        ],
        id=uuid4(),
    )
    assert event.find_resource_label("related:aws:ecs:name") == "from-ecs"


def test_finding_resource_label_uses_first_related_in_most_specific_role():
    event = Event(
        occurred=now("UTC"),
        event="hello",
        resource={
            "prefect.resource.id": "hello",
            "related:aws:ecs:name": "should-not-fallback",
        },
        related=[
            {
                "prefect.resource.id": "related-1",
                "prefect.resource.role": "aws",
                "ecs:name": "from-aws",
            },
            {
                "prefect.resource.id": "related-2",
                "prefect.resource.role": "aws:ecs",
            },
            {
                "prefect.resource.id": "related-3",
                "prefect.resource.role": "aws:ecs",
                "name": "from-second-ecs",
            },
        ],
        id=uuid4(),
    )
    assert event.find_resource_label("related:aws:ecs:name") is None


def test_finding_resource_label_uses_first_related_in_role():
    event = Event(
        occurred=now("UTC"),
        event="hello",
        resource={
            "prefect.resource.id": "hello",
            "related:role-1:missing": "should-not-fallback",
        },
        related=[
            {
                "prefect.resource.id": "related-1",
                "prefect.resource.role": "role-1",
            },
            {
                "prefect.resource.id": "related-2",
                "prefect.resource.role": "role-1",
                "missing": "later",
            },
        ],
        id=uuid4(),
    )
    assert event.find_resource_label("related:role-1:missing") is None


def test_finding_resource_in_role(example_event: Event):
    assert example_event.resource_in_role["role-1"].id == "related-1"
    assert example_event.resource_in_role["role-2"].id == "related-3"

    with pytest.raises(KeyError):
        assert example_event.resource_in_role["role-3"] is None


def test_finding_resources_in_role(example_event: Event):
    assert [r.id for r in example_event.resources_in_role["role-1"]] == [
        "related-1",
        "related-2",
    ]
    assert [r.id for r in example_event.resources_in_role["role-2"]] == ["related-3"]
    assert example_event.resources_in_role["role-3"] == []
