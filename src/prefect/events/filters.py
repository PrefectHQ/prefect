from __future__ import annotations

import datetime
from typing import Optional, Union
from uuid import UUID

from pydantic import Field

import prefect.types._datetime
from prefect._internal.schemas.bases import PrefectBaseModel
from prefect.types import DateTime
from prefect.utilities.collections import AutoEnum

from .schemas.events import (
    Event,
    RelatedResource,
    Resource,
    ResourceSpecification,
)


def _matches_like_expression(expected: str, value: str | None) -> bool:
    """Match a label value the way the query path does: `*` and `?` are
    wildcards anywhere in the expression (translated to SQL LIKE `%`/`_`),
    and a leading `!` negates the match.

    Matching splits the expression into the literal segments between
    `*`s instead of translating it to a regex or simulating it position
    by position: a subscriber-supplied pattern must not stall the stream
    dispatch path with backtracking (many `*` segments), quadratic
    rescans (one `*` before a long literal that never matches), or
    preparation that grows with the pattern length (a long literal
    against an equally long value). Anchored segments are checked with
    `startswith` and unanchored segments are located with `str.find`,
    so the scanning happens in C string operations rather than a
    Python loop over pattern positions.
    """
    if value is None:
        return False

    negated = expected.startswith("!")
    expression = expected.removeprefix("!")
    # Every non-`*` character must consume one character of the value,
    # so a pattern whose minimum match length exceeds the value cannot
    # match, and a pattern without `*` must match the value's length
    # exactly. `count` keeps this check a single linear scan.
    star_count = expression.count("*")
    minimum_length = len(expression) - star_count
    if minimum_length > len(value) or (not star_count and minimum_length != len(value)):
        return negated

    def segment_matches_at(segment: str, start: int) -> bool:
        # The caller guarantees the segment fits at `start`; only the
        # literal runs between `?` wildcards need checking.
        if "?" not in segment:
            return value.startswith(segment, start)
        if not segment.strip("?"):
            return True
        offset = start
        for run in segment.split("?"):
            if run and not value.startswith(run, offset):
                return False
            offset += len(run) + 1
        return True

    def find_segment(segment: str, start: int, limit: int) -> int | None:
        # Earliest match of `segment` at or after `start` that ends by
        # `limit`, returned as its end offset. The segment's longest
        # literal run anchors the search via `str.find`; the remaining
        # runs are then verified at their fixed offsets.
        runs: list[tuple[int, str]] = []
        offset = 0
        for run in segment.split("?"):
            if run:
                runs.append((offset, run))
            offset += len(run) + 1
        if not runs:
            end = start + len(segment)
            return end if end <= limit else None
        anchor_offset, anchor = max(runs, key=lambda item: len(item[1]))
        search_from = start + anchor_offset
        search_until = limit - (len(segment) - anchor_offset - len(anchor))
        while True:
            found = value.find(anchor, search_from, search_until)
            if found == -1:
                return None
            candidate = found - anchor_offset
            if all(
                value.startswith(run, candidate + run_offset)
                for run_offset, run in runs
                if run_offset != anchor_offset
            ):
                return candidate + len(segment)
            search_from = found + 1

    segments = expression.split("*")
    if len(segments) == 1:
        match = segment_matches_at(segments[0], 0)
        return not match if negated else match

    # The last segment is anchored to the end of the value unless the
    # expression ends with `*`; everything before it must end by then.
    last = segments[-1]
    limit = len(value) - len(last)
    match = limit >= 0
    position = 0
    first = segments[0]
    if match and first:
        match = len(first) <= limit and segment_matches_at(first, 0)
        position = len(first)
    if match:
        for segment in segments[1:-1]:
            if not segment:
                continue
            end = find_segment(segment, position, limit)
            if end is None:
                match = False
                break
            position = end
    if match and last:
        match = position <= limit and segment_matches_at(last, limit)
    return not match if negated else match


class AutomationFilterId(PrefectBaseModel):
    """Filter by `Automation.id`."""

    any_: Optional[list[UUID]] = Field(
        default=None, description="A list of automation ids to include"
    )


class AutomationFilterCreated(PrefectBaseModel):
    """Filter by `Automation.created`."""

    before_: Optional[DateTime] = Field(
        default=None,
        description="Only include automations created before this datetime",
    )


class AutomationFilterName(PrefectBaseModel):
    """Filter by `Automation.created`."""

    any_: Optional[list[str]] = Field(
        default=None,
        description="Only include automations with names that match any of these strings",
    )


class AutomationFilterTags(PrefectBaseModel):
    """Filter by `Automation.tags`."""

    all_: Optional[list[str]] = Field(
        default=None,
        examples=[["tag-1", "tag-2"]],
        description="A list of tags. Automations will be returned only if their tags are a superset of the list",
    )
    any_: Optional[list[str]] = Field(
        default=None,
        examples=[["tag-1", "tag-2"]],
        description="A list of tags. Automations will be returned if their tags contain any of the tags in the list",
    )
    is_null_: Optional[bool] = Field(
        default=None,
        description="If true, only include automations without tags",
    )


class AutomationFilter(PrefectBaseModel):
    id: Optional[AutomationFilterId] = Field(
        default=None, description="Filter criteria for `Automation.id`"
    )
    name: Optional[AutomationFilterName] = Field(
        default=None, description="Filter criteria for `Automation.name`"
    )
    created: Optional[AutomationFilterCreated] = Field(
        default=None, description="Filter criteria for `Automation.created`"
    )
    tags: Optional[AutomationFilterTags] = Field(
        default=None, description="Filter criteria for `Automation.tags`"
    )


class EventDataFilter(PrefectBaseModel, extra="forbid"):  # type: ignore[call-arg]
    """A base class for filtering event data."""

    def get_filters(self) -> list["EventDataFilter"]:
        filters: list[EventDataFilter] = []
        for filter in [
            getattr(self, name) for name in self.__class__.model_fields.keys()
        ]:
            # Any embedded list of filters are flattened and thus ANDed together
            subfilters: list[EventDataFilter] = (
                filter if isinstance(filter, list) else [filter]
            )

            for subfilter in subfilters:
                if not isinstance(subfilter, EventDataFilter):
                    continue

                filters.append(subfilter)

        return filters

    def includes(self, event: Event) -> bool:
        """Does the given event match the criteria of this filter?"""
        return all(filter.includes(event) for filter in self.get_filters())

    def excludes(self, event: Event) -> bool:
        """Would the given filter exclude this event?"""
        return not self.includes(event)


class EventOccurredFilter(EventDataFilter):
    since: DateTime = Field(
        default_factory=lambda: (
            prefect.types._datetime.start_of_day(prefect.types._datetime.now("UTC"))
            - datetime.timedelta(days=180)
        ),
        description="Only include events after this time (inclusive)",
    )
    until: DateTime = Field(
        default_factory=lambda: prefect.types._datetime.now("UTC"),
        description="Only include events prior to this time (inclusive)",
    )

    def includes(self, event: Event) -> bool:
        return self.since <= event.occurred <= self.until


class EventNameFilter(EventDataFilter):
    prefix: Optional[list[str]] = Field(
        default=None, description="Only include events matching one of these prefixes"
    )
    exclude_prefix: Optional[list[str]] = Field(
        default=None, description="Exclude events matching one of these prefixes"
    )

    name: Optional[list[str]] = Field(
        default=None,
        description="Only include events matching one of these names exactly",
    )
    exclude_name: Optional[list[str]] = Field(
        default=None, description="Exclude events matching one of these names exactly"
    )

    def includes(self, event: Event) -> bool:
        if self.prefix:
            if not any(event.event.startswith(prefix) for prefix in self.prefix):
                return False

        if self.exclude_prefix:
            if any(event.event.startswith(prefix) for prefix in self.exclude_prefix):
                return False

        if self.name:
            if not any(event.event == name for name in self.name):
                return False

        if self.exclude_name:
            if any(event.event == name for name in self.exclude_name):
                return False

        return True


class EventResourceFilter(EventDataFilter):
    id: Optional[list[str]] = Field(
        default=None, description="Only include events for resources with these IDs"
    )
    id_prefix: Optional[list[str]] = Field(
        default=None,
        description=(
            "Only include events for resources with IDs starting with these prefixes."
        ),
    )
    labels: Optional[ResourceSpecification] = Field(
        default=None, description="Only include events for resources with these labels"
    )
    distinct: bool = Field(
        default=False,
        description="Only include events for distinct resources",
    )

    def includes(self, event: Event) -> bool:
        if self.id:
            if not any(event.resource.id == resource_id for resource_id in self.id):
                return False

        if self.id_prefix:
            if not any(
                event.resource.id.startswith(prefix) for prefix in self.id_prefix
            ):
                return False

        if self.labels:
            if not self.labels.matches(event.resource):
                return False

        return True


class EventRelatedFilter(EventDataFilter):
    id: Optional[list[str]] = Field(
        default=None,
        description="Only include events for related resources with these IDs",
    )
    role: Optional[list[str]] = Field(
        default=None,
        description="Only include events for related resources in these roles",
    )
    resources_in_roles: Optional[list[tuple[str, str]]] = Field(
        default=None,
        description=(
            "Only include events with specific related resources in specific roles"
        ),
    )
    labels: Optional[ResourceSpecification] = Field(
        default=None,
        description="Only include events for related resources with these labels",
    )

    def includes(self, event: Event) -> bool:
        # An empty labels specification is absent in the query path
        # (`if self.labels:`), so it must not activate the filter here.
        if not (self.id or self.role or self.resources_in_roles or self.labels):
            return True

        return any(self._includes(related) for related in event.related)

    def _includes(self, related: RelatedResource) -> bool:
        if self.id and related.id not in self.id:
            return False

        if self.role and related.role not in self.role:
            return False

        if (
            self.resources_in_roles
            and (related.id, related.role) not in self.resources_in_roles
        ):
            return False

        if self.labels:
            labels = self.labels.deepcopy()
            # The query path matches the role label exactly
            # (resource_role.in_(roles)), not as a glob/negation like other
            # labels, so the stream path must do the same. Other labels go
            # through SQL LIKE in the query path, where * and ? are
            # wildcards anywhere in the expression.
            # Empty id/role lists are dropped by the query path
            # (`if resource_ids := labels.pop(...)`), so they must not
            # reject every related resource here either.
            resource_ids = labels.pop("prefect.resource.id", None)
            if resource_ids and not any(
                _matches_like_expression(candidate, related.id)
                for candidate in resource_ids
            ):
                return False
            roles = labels.pop("prefect.resource.role", None)
            if roles and related.role not in roles:
                return False
            if labels and not all(
                any(
                    _matches_like_expression(candidate, related.get(label))
                    for candidate in values
                )
                for label, values in labels.items()
            ):
                return False

        return True


class EventAnyResourceFilter(EventDataFilter):
    id: Optional[list[str]] = Field(
        default=None, description="Only include events for resources with these IDs"
    )
    id_prefix: Optional[list[str]] = Field(
        default=None,
        description=(
            "Only include events for resources with IDs starting with these prefixes"
        ),
    )
    labels: Optional[ResourceSpecification] = Field(
        default=None,
        description="Only include events for related resources with these labels",
    )

    def includes(self, event: Event) -> bool:
        resources = [event.resource] + event.related
        if not any(self._includes(resource) for resource in resources):
            return False
        return True

    def _includes(self, resource: Resource) -> bool:
        if self.id:
            if not any(resource.id == resource_id for resource_id in self.id):
                return False

        if self.id_prefix:
            if not any(resource.id.startswith(prefix) for prefix in self.id_prefix):
                return False

        if self.labels:
            if not self.labels.matches(resource):
                return False

        return True


class EventIDFilter(EventDataFilter):
    id: Optional[list[UUID]] = Field(
        default=None, description="Only include events with one of these IDs"
    )

    def includes(self, event: Event) -> bool:
        if self.id:
            if not any(event.id == id for id in self.id):
                return False

        return True


class EventTextFilter(EventDataFilter):
    """Filter by text search across event content."""

    query: str = Field(
        description="Text search query string",
        examples=[
            "error",
            "error -debug",
            '"connection timeout"',
            "+required -excluded",
        ],
        max_length=200,
    )


class EventOrder(AutoEnum):
    ASC = "ASC"
    DESC = "DESC"


class EventFilter(EventDataFilter):
    occurred: EventOccurredFilter = Field(
        default_factory=lambda: EventOccurredFilter(),
        description="Filter criteria for when the events occurred",
    )
    event: Optional[EventNameFilter] = Field(
        default=None,
        description="Filter criteria for the event name",
    )
    resource: Optional[EventResourceFilter] = Field(
        default=None,
        description="Filter criteria for the resource of the event",
    )
    related: Optional[Union[EventRelatedFilter, list[EventRelatedFilter]]] = Field(
        default=None,
        description="Filter criteria for the related resources of the event",
    )
    any_resource: Optional[
        Union[EventAnyResourceFilter, list[EventAnyResourceFilter]]
    ] = Field(
        default=None,
        description="Filter criteria for any resource involved in the event",
    )
    id: EventIDFilter = Field(
        default_factory=lambda: EventIDFilter(id=[]),
        description="Filter criteria for the events' ID",
    )
    text: Optional[EventTextFilter] = Field(
        default=None,
        description="Filter criteria for text search across event content",
    )

    order: EventOrder = Field(
        default=EventOrder.DESC,
        description="The order to return filtered events",
    )
