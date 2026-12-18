"""Tests for the root CLI app in `prefect.cli._app`."""

import io
import sys

import pytest

from prefect.cli._app import _ensure_utf8_stdio, _normalize_command_names, app
from prefect.testing.cli import invoke_and_assert


class TestUsageErrorExitCode:
    @pytest.mark.parametrize(
        "command",
        [
            ["definitely-not-a-command"],
            ["config", "view", "--definitely-not-an-option"],
            ["work-pool", "create"],
        ],
    )
    def test_usage_error_exits_with_code_1(self, command: list[str]):
        """cyclopts exits with 2 on usage errors; the Prefect CLI exits with 1."""
        invoke_and_assert(command, expected_code=1)

    def test_entrypoint_usage_error_exits_with_code_1(
        self, monkeypatch: pytest.MonkeyPatch
    ):
        monkeypatch.setattr(sys, "argv", ["prefect", "definitely-not-a-command"])
        with pytest.raises(SystemExit) as exc_info:
            app()
        assert exc_info.value.code == 1


class TestCommandNameMatching:
    @pytest.mark.parametrize(
        ("tokens", "expected"),
        [
            (("work_pool", "ls"), ("work-pool", "ls")),
            (("WorkPool", "LS"), ("work-pool", "ls")),
            (("flows", "ls"), ("flows", "ls")),
            (
                ("work_pool", "set_concurrency_limit", "my_pool", "5"),
                ("work-pool", "set-concurrency-limit", "my_pool", "5"),
            ),
            (("work_pool", "--help"), ("work-pool", "--help")),
            (("work-pool", "--json", "l_s"), ("work-pool", "--json", "l_s")),
            (("definitely-not-a-command",), ("definitely-not-a-command",)),
        ],
    )
    def test_normalize_command_names(
        self, tokens: tuple[str, ...], expected: tuple[str, ...]
    ):
        assert _normalize_command_names(tokens) == expected

    def test_runs_command_given_with_underscores(self):
        invoke_and_assert(
            ["work_pool", "set_concurrency_limit", "--help"],
            expected_output_contains="Usage: prefect work-pool set-concurrency-limit",
        )

    def test_unmatched_command_is_a_usage_error(self):
        invoke_and_assert(
            ["work_pol", "ls"],
            expected_code=1,
            expected_output_contains='Unknown command "work_pol"',
        )


class TestListCommandsRejectNegativePagination:
    @pytest.mark.parametrize(
        "command",
        [
            ["artifact", "ls", "--limit", "-1"],
            ["artifact", "inspect", "my-key", "--limit", "-1"],
            ["concurrency-limit", "ls", "--limit", "-1"],
            ["concurrency-limit", "ls", "--offset", "-1"],
            ["flow", "ls", "--limit", "-1"],
            ["flow-run", "ls", "--limit", "-1"],
            ["task-run", "ls", "--limit", "-1"],
            ["variable", "ls", "--limit", "-1"],
        ],
    )
    def test_negative_value_is_a_usage_error(self, command: list[str]):
        invoke_and_assert(
            command,
            expected_output_contains="Must be >= 0.",
            expected_code=1,
        )


class TestEnsureUtf8Stdio:
    def test_reconfigures_legacy_encoded_stream(self, monkeypatch: pytest.MonkeyPatch):
        buffer = io.BytesIO()
        stream = io.TextIOWrapper(buffer, encoding="cp1252", errors="strict")
        monkeypatch.setattr(sys, "stdout", stream)
        monkeypatch.setattr(sys, "stderr", stream)

        # The braille spinner frame from #16981 cannot be encoded as cp1252
        with pytest.raises(UnicodeEncodeError):
            stream.write("\u280b")
            stream.flush()

        _ensure_utf8_stdio()

        stream.write("\u280b")
        stream.flush()
        assert "\u280b" in buffer.getvalue().decode("utf-8")

    def test_utf8_stream_is_left_unchanged(self, monkeypatch: pytest.MonkeyPatch):
        buffer = io.BytesIO()
        stream = io.TextIOWrapper(buffer, encoding="utf-8", errors="strict")
        monkeypatch.setattr(sys, "stdout", stream)
        monkeypatch.setattr(sys, "stderr", stream)

        _ensure_utf8_stdio()

        assert stream.encoding == "utf-8"
        stream.write("\u280b")
        stream.flush()
        assert "\u280b" in buffer.getvalue().decode("utf-8")

    def test_stream_without_reconfigure_does_not_raise(
        self, monkeypatch: pytest.MonkeyPatch
    ):
        class _Stream:
            encoding = "cp1252"

        monkeypatch.setattr(sys, "stdout", _Stream())
        monkeypatch.setattr(sys, "stderr", _Stream())

        _ensure_utf8_stdio()
