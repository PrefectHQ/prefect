from __future__ import annotations

import sys
from collections.abc import Iterable
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Optional, Sequence, Union
from uuid import UUID
from zoneinfo import ZoneInfo

import sqlalchemy as sa
from pydantic import Field, PrivateAttr
from sqlalchemy import orm
from sqlalchemy.sql import Select

import prefect.types._datetime
from prefect.server.database import PrefectDBInterface, db_injector
from prefect.server.schemas.filters import (
    PrefectFilterBaseModel,
    PrefectOperatorFilterBaseModel,
)
from prefect.server.utilities.schemas.bases import PrefectBaseModel
from prefect.server.utilities.text_search_parser import (
    parse_text_search_query,
)
from prefect.types import DateTime
from prefect.utilities.collections import AutoEnum

from .schemas.events import (
    Event,
    RelatedResource,
    Resource,
    ResourceSpecification,
)

if TYPE_CHECKING:
    from sqlalchemy.sql.expression import ColumnElement, ColumnExpressionArgument


class AutomationFilterId(PrefectFilterBaseModel):
    """Filter by `Automation.id`."""

    any_: Optional[list[UUID]] = Field(
        default=None, description="A list of automation ids to include"
    )

    def _get_filter_list(self, db: PrefectDBInterface) -> list[sa.ColumnElement[bool]]:
        if self.any_ is not None:
            return [db.Automation.id.in_(self.any_)]
        return []


class AutomationFilterCreated(PrefectFilterBaseModel):
    """Filter by `Automation.created`."""

    before_: Optional[DateTime] = Field(
        default=None,
        description="Only include automations created before this datetime",
    )

    def _get_filter_list(
        self, db: PrefectDBInterface
    ) -> Iterable[sa.ColumnElement[bool]]:
        if self.before_ is not None:
            return [db.Automation.created <= self.before_]
        return ()


class AutomationFilterName(PrefectFilterBaseModel):
    """Filter by `Automation.created`."""

    any_: Optional[list[str]] = Field(
        default=None,
        description="Only include automations with names that match any of these strings",
    )

    def _get_filter_list(self, db: PrefectDBInterface) -> list[sa.ColumnElement[bool]]:
        if self.any_ is not None:
            return [db.Automation.name.in_(self.any_)]
        return []


class AutomationFilterTags(PrefectOperatorFilterBaseModel):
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
        default=None, description="If true, only include automations without tags"
    )

    def _get_filter_list(
        self, db: PrefectDBInterface
    ) -> Iterable[sa.ColumnExpressionArgument[bool]]:
        from prefect.server.schemas.filters import _as_array

        filters: list[sa.ColumnElement[bool]] = []
        if self.all_ is not None:
            filters.append(db.Automation.tags.has_all(_as_array(self.all_)))
        if self.any_ is not None:
            filters.append(db.Automation.tags.has_any(_as_array(self.any_)))
        if self.is_null_ is not None:
            filters.append(
                db.Automation.tags == [] if self.is_null_ else db.Automation.tags != []
            )
        return filters


class AutomationFilter(PrefectOperatorFilterBaseModel):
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

    def _get_filter_list(
        self, db: PrefectDBInterface
    ) -> Iterable[sa.ColumnExpressionArgument[bool]]:
        filters: list[sa.ColumnExpressionArgument[bool]] = []

        if self.id is not None:
            filters.append(self.id.as_sql_filter())
        if self.name is not None:
            filters.append(self.name.as_sql_filter())
        if self.created is not None:
            filters.append(self.created.as_sql_filter())
        if self.tags is not None:
            filters.append(self.tags.as_sql_filter())

        return filters


class EventDataFilter(PrefectBaseModel, extra="forbid"):
    """A base class for filtering event data."""

    _top_level_filter: Optional[Select[tuple[UUID]]] = PrivateAttr(None)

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

                subfilter._top_level_filter = self._top_level_filter
                filters.append(subfilter)

        return filters

    def includes(self, event: Event) -> bool:
        """Does the given event match the criteria of this filter?"""
        return all(filter.includes(event) for filter in self.get_filters())

    def excludes(self, event: Event) -> bool:
        """Would the given filter exclude this event?"""
        return not self.includes(event)

    def build_where_clauses(self) -> Sequence["ColumnExpressionArgument[bool]"]:
        """Convert the criteria to a WHERE clause."""
        clauses: list["ColumnExpressionArgument[bool]"] = []
        for filter in self.get_filters():
            clauses.extend(filter.build_where_clauses())
        return clauses


class EventOccurredFilter(EventDataFilter):
    since: DateTime = Field(
        default_factory=lambda: (
            prefect.types._datetime.start_of_day(prefect.types._datetime.now("UTC"))
            - timedelta(days=180)
        ),
        description="Only include events after this time (inclusive)",
    )
    until: DateTime = Field(
        default_factory=lambda: prefect.types._datetime.now("UTC"),
        description="Only include events prior to this time (inclusive)",
    )

    def clamp(self, max_duration: timedelta) -> None:
        """Limit how far the query can look back based on the given duration"""
        # Using datetime.now() instead of prefect.types._datetime.now() to avoid
        # dropping timezone information which happens if pendulum is used
        earliest = datetime.now(ZoneInfo("UTC")) - max_duration
        self.since = max(earliest, self.since)

    def includes(self, event: Event) -> bool:
        return self.since <= event.occurred <= self.until

    @db_injector
    def build_where_clauses(
        self, db: PrefectDBInterface
    ) -> Sequence["ColumnExpressionArgument[bool]"]:
        return [
            db.Event.occurred >= self.since,
            db.Event.occurred <= self.until,
        ]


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

    @db_injector
    def build_where_clauses(
        self, db: PrefectDBInterface
    ) -> Sequence["ColumnExpressionArgument[bool]"]:
        filters: list["ColumnExpressionArgument[bool]"] = []

        if self.prefix:
            filters.append(
                sa.or_(
                    *(
                        db.Event.event.startswith(prefix, autoescape=True)
                        for prefix in self.prefix
                    )
                )
            )

        if self.exclude_prefix:
            filters.extend(
                sa.not_(db.Event.event.startswith(prefix, autoescape=True))
                for prefix in self.exclude_prefix
            )

        if self.name:
            filters.append(db.Event.event.in_(self.name))

        if self.exclude_name:
            filters.append(db.Event.event.not_in(self.exclude_name))

        return filters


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


def _is_like_match_expression(
    column: orm.InstrumentedAttribute,
    match_expression: str,
    *,
    case_sensitive: bool = False,
) -> sa.BinaryExpression:
    """Translate a match expression to a SQL LIKE expression.

    With `case_sensitive`, use SQLite's GLOB operator instead: SQLite LIKE
    is ASCII case-insensitive, while GLOB is case-sensitive and uses the
    same `*` and `?` wildcards as match expressions. (Postgres LIKE is
    already case-sensitive, so callers only request this on SQLite.)
    """
    is_negated = match_expression.startswith("!")
    pattern = match_expression.removeprefix("!")

    if case_sensitive:
        # GLOB treats `[...]` as a character class, so escape literal `[`.
        expression = column.op("GLOB")(pattern.replace("[", "[[]"))
    else:
        translation = str.maketrans(
            {"*": "%", "?": "_", "\\": "\\\\", "%": "\\%", "_": "\\_"}
        )
        expression = column.like(pattern.translate(translation), escape="\\")

    return ~expression if is_negated else expression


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

    @db_injector
    def build_where_clauses(
        self, db: PrefectDBInterface
    ) -> Sequence["ColumnExpressionArgument[bool]"]:
        filters: list["ColumnExpressionArgument[bool]"] = []

        # If we're doing an exact or prefix search on resource_id, this is efficient
        # enough to do on the events table without going to the event_resources table

        if self.id:
            filters.append(db.Event.resource_id.in_(self.id))

        if self.id_prefix:
            filters.append(
                sa.or_(
                    *(
                        db.Event.resource_id.startswith(prefix, autoescape=True)
                        for prefix in self.id_prefix
                    )
                )
            )

        if self.labels:
            labels = self.labels.deepcopy()

            # We are explicitly searching for the primary resource here so the
            # resource_role must be ''
            label_filters = [db.EventResource.resource_role == ""]

            # On the event_resources table, resource_id is unpacked
            # into a column, so we should search for it there
            if resource_ids := labels.pop("prefect.resource.id", None):
                resource_id_column = db.EventResource.resource_id
                label_filter = sa.or_(
                    *(
                        _is_like_match_expression(resource_id_column, match_expression)
                        for match_expression in resource_ids
                    )
                )
                label_filters.append(label_filter)

            if labels:
                for _, (label, values) in enumerate(labels.items()):
                    # Empty label value arrays should match nothing
                    if not values:
                        label_filters.append(sa.false())
                        continue

                    label_column = db.EventResource.resource[label].astext
                    label_filter = sa.or_(
                        *(
                            _is_like_match_expression(label_column, match_expression)
                            for match_expression in values
                        )
                    )
                    label_filters.append(label_filter)

            assert self._top_level_filter is not None
            filters.append(
                db.Event.id.in_(self._top_level_filter.where(*label_filters))
            )

        return filters


class EventRelatedFilter(EventDataFilter):
    id: Optional[list[str]] = Field(
        None, description="Only include events for related resources with these IDs"
    )
    role: Optional[list[str]] = Field(
        None, description="Only include events for related resources in these roles"
    )
    resources_in_roles: Optional[list[tuple[str, str]]] = Field(
        None,
        description=(
            "Only include events with specific related resources in specific roles"
        ),
    )
    labels: Optional[ResourceSpecification] = Field(
        None, description="Only include events for related resources with these labels"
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

    @db_injector
    def build_where_clauses(
        self, db: PrefectDBInterface
    ) -> Sequence["ColumnExpressionArgument[bool]"]:
        filters: list["ColumnExpressionArgument[bool]"] = []

        if self.id:
            filters.append(db.EventResource.resource_id.in_(self.id))

        if self.role:
            filters.append(db.EventResource.resource_role.in_(self.role))

        if self.resources_in_roles:
            filters.append(
                sa.or_(
                    *(
                        sa.and_(
                            db.EventResource.resource_id == resource_id,
                            db.EventResource.resource_role == role,
                        )
                        for resource_id, role in self.resources_in_roles
                    )
                )
            )

        if self.labels:
            label_filters: list[ColumnElement[bool]] = []
            labels = self.labels.deepcopy()
            # The in-memory stream filter matches labels case-sensitively,
            # so the query path must too; on SQLite that means GLOB, as
            # its LIKE is ASCII case-insensitive.
            case_sensitive = db.dialect().name == "sqlite"

            # On the event_resources table, resource_id and resource_role are unpacked
            # into columns, so we should search there for them
            if resource_ids := labels.pop("prefect.resource.id", None):
                resource_id_column = db.EventResource.resource_id
                label_filter = sa.or_(
                    *(
                        _is_like_match_expression(
                            resource_id_column,
                            match_expression,
                            case_sensitive=case_sensitive,
                        )
                        for match_expression in resource_ids
                    )
                )
                label_filters.append(label_filter)

            if roles := labels.pop("prefect.resource.role", None):
                label_filters.append(db.EventResource.resource_role.in_(roles))

            if labels:
                for _, (label, values) in enumerate(labels.items()):
                    # Empty label value arrays should match nothing
                    if not values:
                        label_filters.append(sa.false())
                        continue

                    label_column = db.EventResource.resource[label].astext
                    label_filter = sa.or_(
                        *(
                            _is_like_match_expression(
                                label_column,
                                match_expression,
                                case_sensitive=case_sensitive,
                            )
                            for match_expression in values
                        )
                    )
                    label_filters.append(label_filter)

            filters.append(sa.and_(*label_filters))

        if filters:
            # This filter is explicitly searching for related resources, so if no other
            # role is specified, and we're doing any kind of filtering with this filter,
            # also filter out primary resources (those with an empty role) for any of
            # these queries
            if not self.role:
                filters.append(db.EventResource.resource_role != "")

            assert self._top_level_filter is not None
            filters = [db.Event.id.in_(self._top_level_filter.where(*filters))]

        return filters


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

    @db_injector
    def build_where_clauses(
        self, db: PrefectDBInterface
    ) -> Sequence["ColumnExpressionArgument[bool]"]:
        filters: list["ColumnExpressionArgument[bool]"] = []

        if self.id:
            filters.append(db.EventResource.resource_id.in_(self.id))

        if self.id_prefix:
            filters.append(
                sa.or_(
                    *[
                        db.EventResource.resource_id.startswith(prefix, autoescape=True)
                        for prefix in self.id_prefix
                    ]
                )
            )

        if self.labels:
            label_filters: list[ColumnElement[bool]] = []
            labels = self.labels.deepcopy()

            # On the event_resources table, resource_id and resource_role are unpacked
            # into columns, so we should search there for them
            if resource_ids := labels.pop("prefect.resource.id", None):
                resource_id_column = db.EventResource.resource_id
                label_filter = sa.or_(
                    *(
                        _is_like_match_expression(resource_id_column, match_expression)
                        for match_expression in resource_ids
                    )
                )
                label_filters.append(label_filter)

            if roles := labels.pop("prefect.resource.role", None):
                label_filters.append(db.EventResource.resource_role.in_(roles))

            if labels:
                for _, (label, values) in enumerate(labels.items()):
                    # Empty label value arrays should match nothing
                    if not values:
                        label_filters.append(sa.false())
                        continue

                    label_column = db.EventResource.resource[label].astext
                    label_filter = sa.or_(
                        *(
                            _is_like_match_expression(label_column, match_expression)
                            for match_expression in values
                        )
                    )
                    label_filters.append(label_filter)

            filters.append(sa.and_(*label_filters))

        if filters:
            assert self._top_level_filter is not None
            filters = [db.Event.id.in_(self._top_level_filter.where(*filters))]

        return filters


class EventIDFilter(EventDataFilter):
    id: Optional[list[UUID]] = Field(
        default=None, description="Only include events with one of these IDs"
    )

    def includes(self, event: Event) -> bool:
        if self.id:
            if not any(event.id == id for id in self.id):
                return False

        return True

    @db_injector
    def build_where_clauses(
        self, db: PrefectDBInterface
    ) -> Sequence["ColumnExpressionArgument[bool]"]:
        filters: list["ColumnExpressionArgument[bool]"] = []

        if self.id:
            filters.append(db.Event.id.in_(self.id))

        return filters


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

    def includes(self, event: Event) -> bool:
        """Check if this text filter includes the given event."""
        # Parse query into components
        parsed = parse_text_search_query(self.query)

        # Build searchable text from all event string fields
        searchable_text = self._build_searchable_text(event).lower()

        # Check include terms (OR logic)
        if parsed.include:
            include_match = any(
                term.lower() in searchable_text for term in parsed.include
            )
            if not include_match:
                return False

        # Check exclude terms (NOT logic)
        if parsed.exclude:
            exclude_match = any(
                term.lower() in searchable_text for term in parsed.exclude
            )
            if exclude_match:
                return False

        # Check required terms (AND logic - future feature)
        if parsed.required:
            required_match = all(
                term.lower() in searchable_text for term in parsed.required
            )
            if not required_match:
                return False

        return True

    def _build_searchable_text(self, event: Event) -> str:
        """Build searchable text from all relevant event fields"""
        text_parts = [
            event.event,  # Event type/name
        ]

        # Add resource VALUES only (not keys)
        text_parts.extend(event.resource.root.values())

        # Add related resource VALUES only (not keys)
        for related in event.related:
            text_parts.extend(related.root.values())

        # Add full payload as string (can include keys and values)
        text_parts.append(str(event.payload))

        return " ".join(text_parts)

    @db_injector
    def build_where_clauses(
        self, db: PrefectDBInterface
    ) -> Sequence["ColumnExpressionArgument[bool]"]:
        """Build SQLAlchemy WHERE clauses for text search"""
        filters: list["ColumnExpressionArgument[bool]"] = []

        if not self.query.strip():
            return filters

        parsed = parse_text_search_query(self.query)

        # Build combined searchable text field
        # This concatenates event, resource VALUES only, related resource VALUES only, and full payload
        event_field = db.Event.event

        payload_field = sa.cast(db.Event.payload, sa.Text)

        # For now, include resource and related as JSON strings - this will find the data
        # even though it also includes keys. We can optimize later to extract only values.
        resource_field = sa.cast(db.Event.resource, sa.Text)
        related_field = sa.cast(db.Event.related, sa.Text)

        # Combine all searchable fields
        searchable_field = sa.func.concat(
            event_field, " ", resource_field, " ", related_field, " ", payload_field
        )

        # Handle include terms (OR logic)
        if parsed.include:
            include_conditions = []
            for term in parsed.include:
                include_conditions.append(
                    sa.func.lower(searchable_field).contains(
                        term.lower(), autoescape=True
                    )
                )

            if include_conditions:
                filters.append(sa.or_(*include_conditions))

        # Handle exclude terms (NOT logic)
        if parsed.exclude:
            exclude_conditions = []
            for term in parsed.exclude:
                exclude_conditions.append(
                    ~sa.func.lower(searchable_field).contains(
                        term.lower(), autoescape=True
                    )
                )

            if exclude_conditions:
                filters.append(sa.and_(*exclude_conditions))

        # Handle required terms (AND logic - future feature)
        if parsed.required:
            required_conditions = []
            for term in parsed.required:
                required_conditions.append(
                    sa.func.lower(searchable_field).contains(
                        term.lower(), autoescape=True
                    )
                )

            if required_conditions:
                filters.append(sa.and_(*required_conditions))

        return filters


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
        default=None, description="Filter criteria for the resource of the event"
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
        default_factory=lambda: EventIDFilter(),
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

    @db_injector
    def build_where_clauses(
        self, db: PrefectDBInterface
    ) -> Sequence["ColumnExpressionArgument[bool]"]:
        self._top_level_filter = self._scoped_event_resources(db)
        result = super().build_where_clauses()
        self._top_level_filter = None
        return result

    def _scoped_event_resources(self, db: PrefectDBInterface) -> Select[tuple[UUID]]:
        """Returns an event_resources query that is scoped to this filter's scope by occurred."""
        query = sa.select(db.EventResource.event_id).where(
            db.EventResource.occurred >= self.occurred.since,
            db.EventResource.occurred <= self.occurred.until,
        )
        return query

    @property
    def logical_limit(self) -> int:
        """The logical limit for this query, which is a maximum number of rows that it
        _could_ return (regardless of what the caller has requested).  May be used as
        an optimization for DB queries"""
        if self.id and self.id.id:
            # If we're asking for a specific set of IDs, the most we could get back is
            # that number of rows
            return len(self.id.id)

        return sys.maxsize
