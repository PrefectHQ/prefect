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
    Python loop over pattern positions. Candidate verification for a
    segment containing `?` is budgeted: if its literal runs almost
    match at many anchor positions, the search switches to
    intersecting the runs' occurrence sets instead of rechecking a
    long run at every candidate. Those intersections are ordered
    across the whole segment (ends and middle first, distinct runs
    round-robin rarest-first), so a segment made of many short runs
    is settled by a few intersections rather than shaving candidates
    one offset at a time from one end.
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

    def segment_matches_at(
        segment: str,
        start: int,
        ordered_runs: list[tuple[int, str]] | None = None,
    ) -> bool:
        # The caller guarantees the segment fits at `start`; only the
        # literal runs between `?` wildcards need checking.
        if ordered_runs is not None:
            return all(
                value.startswith(run, start + offset) for offset, run in ordered_runs
            )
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

    def spread(items: list[int]) -> list[int]:
        # Ends and middle first, then quarters, and so on, so the
        # first few items already span the whole list.
        order: list[int] = []
        seen: set[int] = set()
        queue = [(0, len(items) - 1)]
        head = 0
        while head < len(queue):
            low, high = queue[head]
            head += 1
            for index in (low, high, (low + high) // 2):
                if index not in seen:
                    seen.add(index)
                    order.append(items[index])
            if high - low > 1:
                middle = (low + high) // 2
                queue.append((low, middle))
                queue.append((middle, high))
        return order

    def find_segment_by_occurrence(
        runs: list[tuple[int, str]], segment: str, start: int, limit: int
    ) -> int | None:
        # Candidate start positions as bits in an int, narrowed by
        # intersecting each literal run's occurrence set (shifted by
        # the run's offset within the segment) instead of verifying
        # every run at every candidate position.
        width = limit - len(segment) - start + 1
        if width <= 0:
            return None
        candidates = (1 << width) - 1
        substring = value[start:limit]
        # Rarest distinct runs first, so an absent or rare run settles
        # the search early. `count` is a single C scan per distinct
        # run; only the longest and shortest distinct runs are counted
        # when there are very many of them.
        distinct = sorted({run for _, run in runs}, key=len, reverse=True)
        counts: dict[str, int] = {}
        for run in dict.fromkeys(distinct[:64] + distinct[-64:]):
            count = substring.count(run)
            if count == 0:
                return None
            counts[run] = count
        offsets_by_run: dict[str, list[int]] = {}
        for offset, run in runs:
            offsets_by_run.setdefault(run, []).append(offset)

        # Runs in spread order fail fastest when verifying a candidate
        # directly, because a mismatch near either end is found
        # before scanning every run in segment order. Built lazily:
        # most searches settle by intersection alone.
        verification_runs: list[tuple[int, str]] | None = None

        def get_verification_runs() -> list[tuple[int, str]]:
            nonlocal verification_runs
            if verification_runs is None:
                verification_runs = [
                    runs[index] for index in spread(list(range(len(runs))))
                ]
            return verification_runs

        substring_is_ascii = substring.isascii()
        distinct_characters: set[str] | None = None
        character_masks: dict[str, int] = {}

        def character_mask(character: str) -> int:
            # Occurrence bits for one character, built with C string
            # operations: translate the substring to `1`/`0` markers
            # and parse it as a binary integer (reversed, so bit `i`
            # is position `i`). Scanning occurrences in Python would
            # cost one iteration per occurrence of a frequent run.
            nonlocal distinct_characters
            if character not in character_masks:
                if substring_is_ascii and character.isascii():
                    table = bytes(
                        49 if byte == ord(character) else 48 for byte in range(256)
                    )
                    markers = substring.encode().translate(table)
                else:
                    if distinct_characters is None:
                        distinct_characters = set(substring)
                    translation = {
                        ord(other): "1" if other == character else "0"
                        for other in distinct_characters
                    }
                    markers = substring.translate(translation).encode()
                character_masks[character] = int(markers[::-1], 2)
            return character_masks[character]

        run_masks: dict[str, int] = {}

        def run_mask(run: str) -> int:
            if run not in run_masks:
                if run not in counts:
                    counts[run] = substring.count(run)
                if len(run) <= 128 and counts[run] > 1024:
                    # A frequent short run: intersect its characters'
                    # masks instead of scanning every occurrence.
                    mask = character_mask(run[0])
                    for index, character in enumerate(run[1:], start=1):
                        mask &= character_mask(character) >> index
                else:
                    bits = bytearray((len(substring) + 8) // 8)
                    position = substring.find(run)
                    while position != -1:
                        bits[position >> 3] |= 1 << (position & 7)
                        position = substring.find(run, position + 1)
                    mask = int.from_bytes(bits, "little")
                run_masks[run] = mask
            return run_masks[run]

        remaining_runs = len(runs)
        # A run repeated at evenly spaced offsets (for example the
        # `a`s in `a?a?a...?b`) is intersected for all its offsets at
        # once by repeated doubling: the AND over `2k` consecutive
        # offsets is the AND over `k` offsets intersected with itself
        # shifted by `k` steps, so the whole group costs a
        # logarithmic number of mask operations instead of one
        # intersection per run shaving candidates a position at a
        # time.
        regular_runs: set[str] = set()
        for run, offsets in offsets_by_run.items():
            if len(offsets) <= 64:
                continue
            step = offsets[1] - offsets[0]
            if offsets != list(range(offsets[0], offsets[-1] + 1, step)):
                continue
            regular_runs.add(run)
            mask = run_mask(run)
            block = mask >> offsets[0]
            block_count = 1
            taken = 0
            group = candidates
            while block_count <= len(offsets):
                if len(offsets) & block_count:
                    group &= block >> (taken * step)
                    taken += block_count
                    if not group:
                        break
                block &= block >> (block_count * step)
                block_count *= 2
            candidates = group
            remaining_runs -= len(offsets)
            if not candidates:
                return None
        if remaining_runs == 0:
            earliest = (candidates & -candidates).bit_length() - 1
            return start + earliest + len(segment)

        groups = [
            (run, offsets)
            for run, offsets in offsets_by_run.items()
            if run not in regular_runs
        ]
        if len(groups) <= 128:
            groups.sort(key=lambda item: counts.get(item[0], len(value) + 1))
        spread_offsets = [spread(offsets) for _, offsets in groups]
        # Round-robin over distinct runs, offsets spread within each
        # run: intersecting runs in segment order would let many
        # short runs shave the candidate set one position at a time,
        # while a few spread runs from each distinct literal
        # constrain the whole segment at once.
        ordered: list[tuple[int, str]] = []
        # Only groups with offsets left stay in the rotation, so
        # building the order costs one step per run. Scanning every
        # group once per offset of the largest group would be
        # quadratic when one irregular repeated run (which regular-run
        # compression above cannot fold) sits beside many distinct
        # single-occurrence runs.
        active = [(run, offsets) for (run, _), offsets in zip(groups, spread_offsets)]
        round_index = 0
        while active:
            ordered.extend((offsets[round_index], run) for run, offsets in active)
            active = [
                (run, offsets)
                for run, offsets in active
                if round_index + 1 < len(offsets)
            ]
            round_index += 1

        intersected: set[tuple[int, str]] = set()
        intersections = 0
        index = 0
        while candidates:
            if remaining_runs == 0:
                earliest = (candidates & -candidates).bit_length() - 1
                return start + earliest + len(segment)
            if candidates.bit_count() <= 32:
                break
            if intersections >= 64:
                # Candidates are still dense after many spread
                # intersections, so verify the earliest one directly
                # instead of intersecting every remaining run. If it
                # fails, intersecting the run it failed on removes
                # every candidate that fails the same way.
                earliest = (candidates & -candidates).bit_length() - 1
                candidate = start + earliest
                if segment_matches_at(segment, candidate, get_verification_runs()):
                    return candidate + len(segment)
                for offset, run in get_verification_runs():
                    if not value.startswith(run, candidate + offset):
                        if run in regular_runs or (offset, run) in intersected:
                            candidates ^= 1 << earliest
                        else:
                            candidates &= run_mask(run) >> offset
                            intersected.add((offset, run))
                            remaining_runs -= 1
                        break
                intersections = 0
                continue
            if index >= len(ordered):
                break
            offset, run = ordered[index]
            index += 1
            if (offset, run) in intersected:
                continue
            intersected.add((offset, run))
            remaining_runs -= 1
            candidates &= run_mask(run) >> offset
            intersections += 1
        # Few enough candidates remain to verify directly.
        while candidates:
            lowest = candidates & -candidates
            candidate = start + lowest.bit_length() - 1
            if segment_matches_at(segment, candidate, get_verification_runs()):
                return candidate + len(segment)
            candidates ^= lowest
        return None

    def find_segment(segment: str, start: int, limit: int) -> int | None:
        # Earliest match of `segment` at or after `start` that ends by
        # `limit`, returned as its end offset. The segment's longest
        # literal run anchors the search via `str.find`; the remaining
        # runs are then verified at their fixed offsets. Verification
        # work is budgeted: a segment whose runs almost match at many
        # anchor positions (for example `a...a?a...ab` against a long
        # run of `a`s) would otherwise recheck a long run at every
        # candidate, so past the budget the search switches to
        # intersecting occurrence sets.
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
        other_runs = [item for item in runs if item[0] != anchor_offset]
        budget = 65_536
        work = 0
        search_from = start + anchor_offset
        search_until = limit - (len(segment) - anchor_offset - len(anchor))
        while True:
            found = value.find(anchor, search_from, search_until)
            if found == -1:
                return None
            candidate = found - anchor_offset
            matched = True
            for run_offset, run in other_runs:
                work += len(run) + 1
                if work > budget:
                    return find_segment_by_occurrence(runs, segment, start, limit)
                if not value.startswith(run, candidate + run_offset):
                    matched = False
                    break
            if matched:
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
