"""Tests for the CycloptsCliRunner.

These tests validate that the runner correctly captures output, handles
interactive prompts, isolates global state, and returns proper exit codes.
"""

import os
import sys

import pytest

import prefect.cli._app as _cli
from prefect.testing.cli import CycloptsCliRunner


@pytest.fixture
def runner() -> CycloptsCliRunner:
    return CycloptsCliRunner()


class TestOutputCapture:
    def test_captures_stdout(self, runner):
        result = runner.invoke(["config", "view"])
        assert result.exit_code == 0
        assert "PREFECT_PROFILE" in result.stdout
        assert isinstance(result.stderr, str)
        assert result.output == result.stdout

    def test_exit_code_zero_on_success(self, runner):
        result = runner.invoke(["version"])
        assert result.exit_code == 0
        assert result.exception is None


class TestInteractiveMode:
    """Verify that prompts work correctly when input is provided."""

    def test_confirm_prompt_with_yes(self, runner):
        """Confirm.ask should render the prompt text and accept 'y' input."""
        result = runner.invoke(
            ["profile", "create", "test-runner-profile"],
            input="y\n",
        )
        # The prompt should appear in stdout since is_interactive is True
        assert result.exit_code == 0

    def test_noninteractive_without_input(self, runner):
        """Without input, is_interactive should be False (no TTY stdin)."""
        result = runner.invoke(["config", "view"])
        # Should succeed without prompting
        assert result.exit_code == 0


class TestGlobalStateIsolation:
    """Verify that the runner does not leak state between invocations."""

    def test_global_state_restored(self, runner: CycloptsCliRunner):
        """Restore all globals mutated by one runner invocation."""
        original_stdout = sys.stdout
        original_stderr = sys.stderr
        original_stdin = sys.stdin
        original_columns = os.environ.get("COLUMNS")
        original_console = _cli.console

        runner.invoke(["config", "view"], input="y\n")

        leaked = []
        if sys.stdout is not original_stdout:
            leaked.append("stdout")
        if sys.stderr is not original_stderr:
            leaked.append("stderr")
        if sys.stdin is not original_stdin:
            leaked.append("stdin")
        if os.environ.get("COLUMNS") != original_columns:
            leaked.append("COLUMNS")
        if _cli.console is not original_console:
            leaked.append("console")

        assert leaked == []

    def test_multiple_invocations_isolated(self, runner):
        """Two sequential invocations should not affect each other."""
        result1 = runner.invoke(["config", "view"])
        result2 = runner.invoke(["config", "view"])
        assert result1.exit_code == 0
        assert result2.exit_code == 0
        # Both should produce output (not empty from leaked state)
        assert "PREFECT_PROFILE" in result1.stdout
        assert "PREFECT_PROFILE" in result2.stdout


class TestExitCodes:
    def test_exception_returns_exit_code_1(self, runner):
        """An unhandled exception should result in exit_code=1."""
        result = runner.invoke(["config", "set", "NONEXISTENT_SETTING=value"])
        assert result.exit_code == 1
