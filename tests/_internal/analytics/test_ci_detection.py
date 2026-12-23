"""
Tests for CI environment detection.
"""

import pytest


class TestCIDetection:
    """Test CI environment detection."""

    def test_not_ci_by_default(self, monkeypatch: pytest.MonkeyPatch):
        """Should not detect CI when no CI variables are set."""
        # Clear all known CI variables
        from prefect._internal.analytics.ci_detection import CI_ENV_VARS

        for var in CI_ENV_VARS:
            monkeypatch.delenv(var, raising=False)

        from prefect._internal.analytics.ci_detection import is_ci_environment

        assert is_ci_environment() is False

    def test_detects_ci_environments(self, monkeypatch: pytest.MonkeyPatch):
        from prefect._internal.analytics.ci_detection import (
            CI_ENV_VARS,
            is_ci_environment,
        )

        for var in CI_ENV_VARS:
            monkeypatch.delenv(var, raising=False)

        monkeypatch.setenv("GITHUB_ACTIONS", "true")
        assert is_ci_environment() is True
        assert {
            "CI",
            "GITHUB_ACTIONS",
            "GITLAB_CI",
            "JENKINS_URL",
            "TRAVIS",
            "CIRCLECI",
            "BUILDKITE",
            "TF_BUILD",
            "CODEBUILD_BUILD_ID",
            "BITBUCKET_COMMIT",
            "TEAMCITY_VERSION",
            "DRONE",
            "SEMAPHORE",
            "APPVEYOR",
            "BUDDY",
            "CI_NAME",
        } <= CI_ENV_VARS

    def test_ci_variable_with_any_value(self, monkeypatch: pytest.MonkeyPatch):
        """CI should be detected regardless of variable value."""
        # Clear all CI variables first
        from prefect._internal.analytics.ci_detection import CI_ENV_VARS

        for var in CI_ENV_VARS:
            monkeypatch.delenv(var, raising=False)

        monkeypatch.setenv("CI", "1")

        from prefect._internal.analytics.ci_detection import is_ci_environment

        assert is_ci_environment() is True
