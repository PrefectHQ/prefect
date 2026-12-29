import datetime
from typing import Any
from unittest import mock
from zoneinfo import ZoneInfo

import dateutil.rrule
import pytest

from prefect._internal.schemas.validators import (
    DEFAULT_RRULE_ANCHOR,
    normalize_rrule_string,
    normalize_schedule_rrule,
    validate_parameter_openapi_schema,
    validate_values_conform_to_schema,
)
from prefect.client.schemas.schedules import RRuleSchedule

# Tests for validate_schema function


def test_validate_schema_with_valid_schema():
    schema = {
        "type": "object",
        "properties": {"name": {"type": "string"}},
        "required": ["name"],
    }
    # Should not raise any exception
    validate_parameter_openapi_schema(schema, {"enforce_parameter_schema": True})


def test_validate_schema_with_invalid_schema():
    schema = {"type": "object", "properties": {"name": {"type": "nonexistenttype"}}}
    with pytest.raises(ValueError) as excinfo:
        validate_parameter_openapi_schema(schema, {"enforce_parameter_schema": True})
    assert "The provided schema is not a valid json schema." in str(excinfo.value)
    assert (
        "Schema error: 'nonexistenttype' is not valid under any of the given schemas"
        in str(excinfo.value)
    )


def test_validate_schema_with_none_schema():
    # Should not raise any exception
    validate_parameter_openapi_schema(None, {"enforce_parameter_schema": True})


# Tests for validate_values_conform_to_schema function


def test_validate_values_conform_to_schema_valid_values_valid_schema():
    schema = {
        "type": "object",
        "properties": {"name": {"type": "string"}},
        "required": ["name"],
    }
    values = {"name": "John"}
    # Should not raise any exception
    validate_values_conform_to_schema(values, schema)


def test_validate_values_conform_to_schema_invalid_values_valid_schema():
    schema = {
        "type": "object",
        "properties": {"name": {"type": "string"}},
        "required": ["name"],
    }
    values = {"name": 123}
    with pytest.raises(ValueError) as excinfo:
        validate_values_conform_to_schema(values, schema)
    assert "Validation failed for field 'name'." in str(excinfo.value)
    assert "Failure reason: 123 is not of type 'string'" in str(excinfo.value)


def test_validate_values_conform_to_schema_valid_values_invalid_schema():
    schema = {"type": "object", "properties": {"name": {"type": "nonexistenttype"}}}
    values = {"name": "John"}
    with pytest.raises(ValueError) as excinfo:
        validate_values_conform_to_schema(values, schema)
    assert "The provided schema is not a valid json schema." in str(excinfo.value)
    assert (
        "Schema error: 'nonexistenttype' is not valid under any of the given schemas"
        in str(excinfo.value)
    )


def test_validate_values_conform_to_schema_ignore_required():
    schema = {
        "type": "object",
        "properties": {"name": {"type": "string"}},
        "required": ["name"],
    }
    values = {}
    # Should not raise any exception
    validate_values_conform_to_schema(values, schema, ignore_required=True)

    # Make sure that the schema is not modified
    assert schema == {
        "type": "object",
        "properties": {"name": {"type": "string"}},
        "required": ["name"],
    }


def test_validate_values_ignore_required_preserves_one_of_requirements():
    schema = {
        "type": "object",
        "properties": {
            "choice": {
                "type": "object",
                "oneOf": [{"required": ["a"]}, {"required": ["b"]}],
            },
        },
        "required": ["choice", "optional"],
    }
    validate_values_conform_to_schema(
        {"choice": {"a": 1}}, schema, ignore_required=True
    )
    with pytest.raises(ValueError):
        validate_values_conform_to_schema(
            {"choice": {"a": 1, "b": 2}}, schema, ignore_required=True
        )


def test_validate_values_conform_to_schema_none_values_or_schema():
    # Should not raise any exception for either of these
    validate_values_conform_to_schema(None, {"type": "string"})
    validate_values_conform_to_schema({"name": "John"}, None)
    validate_values_conform_to_schema(None, None)


# Tests guarding against SSRF via remote $ref resolution


EXTERNAL_REFS = [
    "https://a.example.com/schema.json",
    "http://b.example.com.namespace.svc/schema.json",
    "http://169.254.169.254/latest/meta-data/",
]


@pytest.mark.parametrize("ref", EXTERNAL_REFS)
def test_validate_values_external_ref_raises_value_error_without_network(ref: str):
    schema: dict[str, Any] = {"type": "object", "properties": {"x": {"$ref": ref}}}
    with mock.patch("urllib.request.urlopen") as urlopen:
        urlopen.side_effect = AssertionError(
            "validation attempted an outbound network request"
        )
        with pytest.raises(ValueError):
            validate_values_conform_to_schema({"x": 1}, schema)
        urlopen.assert_not_called()


def test_validate_values_in_document_ref_still_validates():
    schema: dict[str, Any] = {
        "type": "object",
        "properties": {"x": {"$ref": "#/$defs/PositiveInt"}},
        "$defs": {"PositiveInt": {"type": "integer", "minimum": 0}},
    }
    with mock.patch("urllib.request.urlopen") as urlopen:
        urlopen.side_effect = AssertionError(
            "validation attempted an outbound network request"
        )
        # Passing instance validates cleanly
        validate_values_conform_to_schema({"x": 5}, schema)
        # Failing instance raises the controlled error
        with pytest.raises(ValueError):
            validate_values_conform_to_schema({"x": -1}, schema)
        urlopen.assert_not_called()


# Tests for normalize_rrule_string (#21362)


class TestNormalizeRRuleString:
    """Unit tests for the rrule normalization helper used by the
    deployment schedule write path. See PrefectHQ/prefect#21362."""

    FIXED_NOW = datetime.datetime(2026, 4, 6, 12, 34, 56)

    @pytest.mark.parametrize(
        "rule, expected_dtstart",
        [
            # MINUTELY/SECONDLY without COUNT get a phase-equivalent
            # recent anchor, computed as the largest k * period before now.
            ("FREQ=MINUTELY;INTERVAL=5", "DTSTART:20260406T123000\n"),
            ("FREQ=MINUTELY", "DTSTART:20260406T123400\n"),
            ("FREQ=SECONDLY;INTERVAL=30", "DTSTART:20260406T123430\n"),
            ("FREQ=SECONDLY", "DTSTART:20260406T123456\n"),
        ],
    )
    def test_high_frequency_rules_get_recent_anchor(self, rule, expected_dtstart):
        assert (
            normalize_rrule_string(rule, now=self.FIXED_NOW) == expected_dtstart + rule
        )

    @pytest.mark.parametrize(
        "rule",
        [
            # Anything we can't safely advance keeps the legacy 2020 anchor.
            "FREQ=HOURLY",
            "FREQ=HOURLY;INTERVAL=2",
            "FREQ=DAILY;BYHOUR=9,17",
            "FREQ=WEEKLY;INTERVAL=2;BYDAY=MO",
            "FREQ=MONTHLY;BYMONTHDAY=15",
            "FREQ=YEARLY;BYMONTH=3;BYDAY=2MO",
            # COUNT counts from dtstart — never advance.
            "FREQ=MINUTELY;COUNT=10",
            "FREQ=SECONDLY;COUNT=100",
            # A zero interval has no period to advance by.
            "FREQ=MINUTELY;INTERVAL=0",
            "FREQ=SECONDLY;INTERVAL=0",
        ],
    )
    def test_unsafe_shapes_get_legacy_anchor(self, rule):
        out = normalize_rrule_string(rule, now=self.FIXED_NOW)
        assert out == f"DTSTART:20200101T000000\n{rule}"

    def test_already_anchored_rule_is_unchanged(self):
        original = "DTSTART:19970902T090000\nRRULE:FREQ=YEARLY;COUNT=2;BYDAY=TU"
        assert normalize_rrule_string(original, now=self.FIXED_NOW) == original

    def test_rdate_only_string_gets_legacy_anchor(self):
        # Rrulesets without an explicit DTSTART fall through to the
        # safe path. Phase-advancing arbitrary rrulesets is out of scope.
        original = "RDATE:20221012T134000Z,20221012T230000Z"
        out = normalize_rrule_string(original, now=self.FIXED_NOW)
        assert out == f"DTSTART:20200101T000000\n{original}"

    @pytest.mark.parametrize(
        "rule",
        [
            "FREQ=MINUTELY;INTERVAL=5",
            "FREQ=SECONDLY;INTERVAL=30",
            "FREQ=HOURLY",
            "FREQ=DAILY;BYHOUR=9,17",
            "FREQ=WEEKLY;INTERVAL=2;BYDAY=MO",
            "FREQ=YEARLY;BYMONTH=3;BYDAY=2MO",
            "FREQ=MINUTELY;COUNT=10",
        ],
    )
    def test_normalized_rule_preserves_forward_occurrence_set(self, rule):
        """The whole point: the normalized rrule must produce the same
        occurrences from `now` forward as the legacy implicit-anchor
        parsing it replaces. This is the correctness invariant."""
        legacy = dateutil.rrule.rrulestr(rule, dtstart=DEFAULT_RRULE_ANCHOR)
        normalized = dateutil.rrule.rrulestr(
            normalize_rrule_string(rule, now=self.FIXED_NOW)
        )
        legacy_dates = list(legacy.xafter(self.FIXED_NOW, count=10))
        new_dates = list(normalized.xafter(self.FIXED_NOW, count=10))
        assert legacy_dates == new_dates

    def test_recent_anchor_keeps_dateutil_cache_small(self):
        """Smoke test for the memory win — a normalized MINUTELY rule
        should populate dateutil's `_cache` with a tiny number of
        entries (~tens), not the millions that the 2020 anchor produced.
        See PrefectHQ/prefect#21362 review thread for the original
        ~660k / ~37 MB measurement."""
        normalized = normalize_rrule_string(
            "FREQ=MINUTELY;INTERVAL=5", now=self.FIXED_NOW
        )
        rr = dateutil.rrule.rrulestr(normalized, cache=True)
        list(rr.xafter(self.FIXED_NOW, count=20))
        # 20 requested + a small look-ahead window from dateutil's
        # generator. The legacy 2020-anchored variant would have ~660k
        # here. Cap generously to keep the test stable.
        assert len(rr._cache) < 200  # pyright: ignore[reportPrivateUsage]


# Tests for the timezone-aware recent anchor (#22455)


class TestNormalizeRRuleStringTimezone:
    """The injected recent anchor is serialized as a floating (offset-less)
    `DTSTART` that `RRuleSchedule.to_rrule` later relabels with the
    schedule's timezone. Its wall-clock digits must be computed in that
    timezone, not UTC, or every occurrence is shifted forward by the
    timezone's UTC offset. See PrefectHQ/prefect#22455."""

    # 08:54 America/Chicago (CDT, UTC-5) == 13:54 UTC.
    DEPLOY_UTC = datetime.datetime(2026, 7, 7, 13, 54, tzinfo=datetime.timezone.utc)

    def test_anchor_uses_schedule_local_wall_clock(self):
        # Deploy at 08:54 CDT: the hourly anchor floors to the local hour
        # (08:00), not the UTC hour (13:00).
        out = normalize_rrule_string(
            "FREQ=MINUTELY;INTERVAL=60",
            now=self.DEPLOY_UTC,
            timezone="America/Chicago",
        )
        assert out.startswith("DTSTART:20260707T080000\n")

    def test_no_timezone_defaults_to_utc(self):
        # Without a timezone the behavior is unchanged: the anchor is the
        # UTC hour, preserving the pre-fix serialization.
        out = normalize_rrule_string("FREQ=MINUTELY;INTERVAL=60", now=self.DEPLOY_UTC)
        assert out.startswith("DTSTART:20260707T130000\n")

    def test_naive_now_treated_as_utc(self):
        # A naive `now` is interpreted as UTC before being localized.
        out = normalize_rrule_string(
            "FREQ=MINUTELY;INTERVAL=60",
            now=self.DEPLOY_UTC.replace(tzinfo=None),
            timezone="America/Chicago",
        )
        assert out.startswith("DTSTART:20260707T080000\n")

    def test_deploy_day_runs_not_suppressed(self):
        """End-to-end: a `BYHOUR` schedule deployed mid-morning keeps its
        remaining same-day runs instead of skipping to the UTC-shifted
        anchor. This is the user-visible symptom in #22455."""
        rrule = "FREQ=MINUTELY;INTERVAL=60;BYHOUR=6,7,8,9,10,11,12,13,14,15,16"
        normalized = normalize_rrule_string(
            rrule, now=self.DEPLOY_UTC, timezone="America/Chicago"
        )
        sched = RRuleSchedule(rrule=normalized, timezone="America/Chicago")
        chi = ZoneInfo("America/Chicago")
        start = datetime.datetime(2026, 7, 7, 0, 0, tzinfo=chi)
        first_day = [
            d.astimezone(chi) for d in sched.to_rrule().xafter(start, count=6, inc=True)
        ]
        # Deploy was at 08:54, so 08:00-16:00 remain schedulable on the
        # deploy day (08:00 <= anchor <= 08:54). Pre-fix, the 13:00 UTC
        # anchor suppressed everything before 13:00 local.
        assert [d.hour for d in first_day] == [8, 9, 10, 11, 12, 13]
        assert all(d.date() == datetime.date(2026, 7, 7) for d in first_day)

    def test_invalid_timezone_falls_back_to_utc(self):
        # `dateutil.tz.gettz` returns None for unknown names; we fall back
        # to UTC rather than raising.
        out = normalize_rrule_string(
            "FREQ=MINUTELY;INTERVAL=60",
            now=self.DEPLOY_UTC,
            timezone="Not/AZone",
        )
        assert out.startswith("DTSTART:20260707T130000\n")

    def test_normalize_schedule_rrule_threads_timezone(self):
        # The `AfterValidator` used on the deployment schedule write path
        # passes the schedule's timezone into the normalizer, so the anchor
        # is stamped with the local hour rather than the UTC hour.
        chi = ZoneInfo("America/Chicago")
        before = datetime.datetime.now(chi)
        normalized = normalize_schedule_rrule(
            RRuleSchedule(rrule="FREQ=MINUTELY;INTERVAL=60", timezone="America/Chicago")
        )
        after = datetime.datetime.now(chi)
        line = normalized.rrule.splitlines()[0]
        assert line.startswith("DTSTART:")
        dt = datetime.datetime.strptime(line[len("DTSTART:") :], "%Y%m%dT%H%M%S")
        # Anchor is floored to the local hour captured during the call.
        assert dt.hour in {before.hour, after.hour}
