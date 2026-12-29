"""Tests for the root CLI app in `prefect.cli._app`."""

import sys
from pathlib import Path

import pytest

from prefect.cli._app import _normalize_command_names, app
from prefect.testing.cli import invoke_and_assert


@pytest.mark.parametrize(
    ("command", "usage"),
    [
        (["init", "--help"], "Usage: prefect init"),
        (["version", "--help"], "Usage: prefect version"),
    ],
)
def test_top_level_leaf_command_help(command: list[str], usage: str):
    invoke_and_assert(
        command,
        expected_code=0,
        expected_output_contains=usage,
    )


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


class TestShellCompletion:
    def test_install_completion_command_installs_script(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ):
        monkeypatch.setattr(Path, "home", lambda: tmp_path)
        completion_script = tmp_path / "completions" / "prefect"

        invoke_and_assert(
            [
                "--install-completion",
                "--shell",
                "bash",
                "--output",
                str(completion_script),
            ],
            expected_output_contains="Completion script installed to",
            echo=False,
        )

        script = completion_script.read_text()
        assert "# Bash completion for prefect" in script
        assert "deployment" in script
        assert (
            f'[ -f "{completion_script}" ] && . "{completion_script}"'
            in (tmp_path / ".bashrc").read_text()
        )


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
