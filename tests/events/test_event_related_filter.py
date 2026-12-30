"""`EventRelatedFilter.includes()` filters events on the websocket stream,
so it must apply the same related-resource criteria as the query path.
"""

from collections.abc import Callable
from datetime import datetime, timezone
from typing import Any
from uuid import UUID

import pytest
import sqlalchemy as sa

from prefect.events.filters import EventRelatedFilter as ClientEventRelatedFilter
from prefect.events.filters import (
    _matches_like_expression as client_matches_like_expression,
)
from prefect.events.schemas.events import Event as ClientEvent
from prefect.server.events.filters import (
    EventRelatedFilter as ServerEventRelatedFilter,
)
from prefect.server.events.filters import _is_like_match_expression
from prefect.server.events.filters import (
    _matches_like_expression as server_matches_like_expression,
)
from prefect.server.events.schemas.events import Event as ServerEvent


def make_event(
    event_class: type[ClientEvent | ServerEvent],
) -> ClientEvent | ServerEvent:
    return event_class(
        occurred=datetime(2026, 12, 29, tzinfo=timezone.utc),
        event="prefect.flow-run.completed",
        id=UUID("00000000-0000-4000-8000-000000000001"),
        resource={"prefect.resource.id": "prefect.flow-run.123"},
        related=[
            {
                "prefect.resource.id": "prefect.deployment.456",
                "prefect.resource.role": "deployment",
                "hello": "world",
            },
            {
                "prefect.resource.id": "prefect.flow.789",
                "prefect.resource.role": "flow",
            },
        ],
    )


@pytest.mark.parametrize(
    "filter_class,event_class",
    [(ClientEventRelatedFilter, ClientEvent), (ServerEventRelatedFilter, ServerEvent)],
)
class TestEventRelatedFilterIncludes:
    def test_no_criteria_includes_everything(
        self,
        filter_class: type[ClientEventRelatedFilter | ServerEventRelatedFilter],
        event_class: type[ClientEvent | ServerEvent],
    ):
        assert filter_class().includes(make_event(event_class))

    @pytest.mark.parametrize(
        "criteria,expected",
        [
            ({"id": ["prefect.deployment.456"]}, True),
            ({"id": ["prefect.deployment.other"]}, False),
            ({"role": ["deployment"]}, True),
            ({"role": ["work-pool"]}, False),
            (
                {"resources_in_roles": [("prefect.deployment.456", "deployment")]},
                True,
            ),
            ({"resources_in_roles": [("prefect.deployment.456", "flow")]}, False),
            ({"labels": {"hello": "world"}}, True),
            ({"labels": {"hello": "moon"}}, False),
            # Label matching is case-sensitive, as in the query path.
            ({"labels": {"hello": "WORLD"}}, False),
            # The role label matches exactly, as in the query path
            # (resource_role.in_(roles)) -- no glob or negation.
            ({"labels": {"prefect.resource.role": "deployment"}}, True),
            ({"labels": {"prefect.resource.role": "deploy*"}}, False),
            ({"labels": {"prefect.resource.role": "!deployment"}}, False),
            # Other labels match as SQL LIKE in the query path: * and ? are
            # wildcards anywhere, and a leading ! negates.
            ({"labels": {"hello": "*orl*"}}, True),
            ({"labels": {"hello": "w?rld"}}, True),
            ({"labels": {"hello": "!*orl*"}}, False),
            # An empty labels specification is absent in the query path.
            ({"labels": {}}, True),
            # Empty id/role label lists are dropped by the query path, but
            # an empty value list for any other label matches nothing.
            ({"labels": {"prefect.resource.id": []}}, True),
            ({"labels": {"prefect.resource.role": []}}, True),
            ({"labels": {"hello": []}}, False),
            # The id label matches as SQL LIKE against the related id.
            ({"labels": {"prefect.resource.id": "prefect.deployment.*"}}, True),
            ({"labels": {"prefect.resource.id": "prefect.work-pool.*"}}, False),
            # All criteria must hold on the same related resource, as in the
            # query path where they constrain a single event_resources row.
            ({"id": ["prefect.deployment.456"], "role": ["flow"]}, False),
            ({"id": ["prefect.deployment.456"], "role": ["deployment"]}, True),
        ],
    )
    def test_related_criteria(
        self,
        filter_class: type[ClientEventRelatedFilter | ServerEventRelatedFilter],
        event_class: type[ClientEvent | ServerEvent],
        criteria: dict[str, Any],
        expected: bool,
    ):
        assert filter_class(**criteria).includes(make_event(event_class)) is expected

    def test_primary_resource_does_not_match(
        self,
        filter_class: type[ClientEventRelatedFilter | ServerEventRelatedFilter],
        event_class: type[ClientEvent | ServerEvent],
    ):
        event = make_event(event_class)
        assert not filter_class(id=["prefect.flow-run.123"]).includes(event)

    def test_no_match_without_related_resources(
        self,
        filter_class: type[ClientEventRelatedFilter | ServerEventRelatedFilter],
        event_class: type[ClientEvent | ServerEvent],
    ):
        event = event_class(
            occurred=datetime(2026, 12, 29, tzinfo=timezone.utc),
            event="prefect.flow-run.completed",
            id=UUID("00000000-0000-4000-8000-000000000001"),
            resource={"prefect.resource.id": "prefect.flow-run.123"},
        )
        assert not filter_class(role=["deployment"]).includes(event)

    def test_empty_labels_includes_event_without_related_resources(
        self,
        filter_class: type[ClientEventRelatedFilter | ServerEventRelatedFilter],
        event_class: type[ClientEvent | ServerEvent],
    ):
        event = event_class(
            occurred=datetime(2026, 12, 29, tzinfo=timezone.utc),
            event="prefect.flow-run.completed",
            id=UUID("00000000-0000-4000-8000-000000000001"),
            resource={"prefect.resource.id": "prefect.flow-run.123"},
        )
        assert filter_class(labels={}).includes(event)


def test_related_label_query_path_is_case_sensitive_on_sqlite():
    """Query-path counterpart to the `includes()` case above: on SQLite
    the related-label expression must not match `world` for `WORLD`."""
    table = sa.table("label_values", sa.column("value", sa.String))
    engine = sa.create_engine("sqlite://")
    with engine.begin() as connection:
        connection.execute(sa.text("CREATE TABLE label_values (value TEXT)"))
        connection.execute(sa.text("INSERT INTO label_values VALUES ('world')"))
        for match_expression, expected in [
            ("world", True),
            ("WORLD", False),
            ("wo*", True),
            ("WO*", False),
            ("!WORLD", True),
        ]:
            clause = _is_like_match_expression(
                table.c.value, match_expression, case_sensitive=True
            )
            found = connection.execute(
                sa.select(sa.func.count()).select_from(table).where(clause)
            ).scalar()
            assert bool(found) is expected, match_expression


@pytest.mark.parametrize(
    "matches_like_expression",
    [client_matches_like_expression, server_matches_like_expression],
)
def test_star_label_patterns_do_not_backtrack(
    matches_like_expression: Callable[[str, str], bool],
):
    # A subscriber-supplied pattern must not stall matching: many `*`
    # segments backtrack catastrophically as a translated regex, and one
    # `*` before a long non-matching literal rescans quadratically with
    # a two-pointer glob match.
    assert not matches_like_expression("*a" * 20 + "*b", "a" * 40)
    assert matches_like_expression("*a" * 20, "a" * 40)
    assert not matches_like_expression("*" + "a" * 100 + "b", "a" * 200)
    assert matches_like_expression("*" + "a" * 100, "a" * 200)
    # A very long pattern against a short value must be rejected before
    # any per-position preparation, however the wildcards are arranged.
    assert not matches_like_expression("a" * 100_000, "a" * 10)
    assert matches_like_expression("!" + "a" * 100_000, "a" * 10)
    assert not matches_like_expression("*a" * 50_000, "a" * 10)
    assert not matches_like_expression("?" * 100_000, "a" * 10)
    # Equally long pattern and value must not make preparation or
    # matching grow with the product of the two lengths.
    assert matches_like_expression("a" * 100_000, "a" * 100_000)
    assert matches_like_expression("*" + "a" * 100_000, "a" * 100_000)
    assert not matches_like_expression("*" + "a" * 99_999 + "b", "a" * 100_000)
    # A `?` between two long literal runs must not make the second
    # run be rechecked at every position where the first run matches.
    assert not matches_like_expression(
        "*" + "a" * 100_000 + "?" + "a" * 99_999 + "b*", "a" * 300_000
    )
    assert matches_like_expression(
        "*" + "a" * 100_000 + "?" + "a" * 99_999 + "b*",
        "a" * 200_000 + "b",
    )
    # A segment made of many short `?`-separated runs must not make
    # candidate narrowing shave positions one offset at a time: the
    # `a` runs almost match throughout the first half of the value
    # and the final `b` run almost matches throughout the second.
    assert not matches_like_expression(
        "*" + "?".join(["a"] * 20_000 + ["b"]) + "*",
        "a" * 60_000 + "xx" + "b" * 60_100,
    )
    assert matches_like_expression(
        "*" + "?".join(["a"] * 20_000 + ["b"]) + "*",
        "ax" * 20_000 + "b",
    )
    # One repeated run at irregular offsets beside many distinct
    # single-occurrence runs must not make ordering the candidate
    # intersections scan every distinct run once per repeated offset:
    # alternating `?` gaps keep the repeated run out of regular-run
    # compression, and the value matches every run except the last.
    distinct = "?".join(chr(0x1000 + i) for i in range(15_000))
    repeated = "aa" + "".join(
        ("?" if i % 2 == 0 else "??") + "aa" for i in range(14_999)
    )
    segment = distinct + "?" + repeated
    value = segment.replace("?", "x")
    assert matches_like_expression("*" + segment + "*", value)
    assert not matches_like_expression("*" + segment + "*", value[:-2] + "bb")
