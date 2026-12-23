import os
import subprocess
from pathlib import Path
from typing import Any

import pytest
import yaml

REPOSITORY_ROOT = Path(__file__).parents[2]
RELEASE_WORKFLOWS = (
    ".github/workflows/docker-images.yaml",
    ".github/workflows/prefect-client-publish.yaml",
    ".github/workflows/python-package.yaml",
)


@pytest.mark.parametrize(
    ("response", "expected"),
    [
        ('{"id":123}', "true"),
        ('{"id":456}', "false"),
        ("{}", None),
        ('{"id":null}', None),
        ('{"id":"123"}', None),
        ('{"id":0}', None),
        ('{"id":1.5}', None),
        ("invalid JSON", None),
        ("", None),
        (None, None),  # gh api failed
    ],
)
def test_latest_release_check(
    response: str | None, expected: str | None, tmp_path: Path
):
    workflow = yaml.safe_load(
        (REPOSITORY_ROOT / ".github/workflows/check-latest-release.yaml").read_text()
    )
    step = next(s for s in workflow["jobs"]["check"]["steps"] if s["id"] == "latest")
    gh = tmp_path / "gh"
    gh.write_text(
        "#!/bin/sh\n"
        '[ "$*" = "api repos/PrefectHQ/prefect/releases/latest" ] || exit 1\n'
        '[ -n "${RESPONSE+x}" ] || exit 1\n'
        'echo "$RESPONSE"\n'
    )
    gh.chmod(0o755)
    output = tmp_path / "output"
    result = subprocess.run(
        ["bash", "-e", "-c", step["run"]],
        env={
            "PATH": f"{tmp_path}{os.pathsep}{os.environ['PATH']}",
            "GITHUB_REPOSITORY": "PrefectHQ/prefect",
            "GITHUB_OUTPUT": str(output),
            "RELEASE_ID": step["env"]["RELEASE_ID"].replace(
                "${{ github.event.release.id }}", "123"
            ),
            **({"RESPONSE": response} if response is not None else {}),
        },
        capture_output=True,
        check=False,
        text=True,
    )

    if expected is None:
        assert result.returncode != 0
        assert not output.exists()
    else:
        assert result.returncode == 0, result.stderr
        assert output.read_text().strip() == f"is_latest={expected}"


def test_docker_downstream_release_gates():
    jobs = yaml.safe_load(
        (REPOSITORY_ROOT / ".github/workflows/docker-images.yaml").read_text()
    )["jobs"]
    check = jobs["check-latest-release"]
    assert check["needs"] == "publish-docker-images"
    assert check["if"] == "github.event_name == 'release'"
    assert check["uses"] == "./.github/workflows/check-latest-release.yaml"

    # A skipped version lookup also skips its dependent image build.
    gated_jobs = [jobs["trigger-integration-test-update"]]
    for integration in ("aws", "azure", "gcp"):
        lookup = f"get-prefect-{integration}-version"
        gated_jobs.append(jobs[lookup])
        assert lookup in jobs[f"trigger-prefect-{integration}-build"]["needs"]

    for job in gated_jobs:
        assert job["needs"] == "check-latest-release"
        assert job["if"] == (
            "needs.check-latest-release.outputs.is_latest == 'true' || "
            "(github.event.release.prerelease && "
            "github.event.release.target_commitish == github.event.repository.default_branch)"
        )

    microvm = jobs["trigger-prefect-aws-microvm-build"]
    assert "check-latest-release" in microvm["needs"]
    assert microvm["if"] == (
        "github.event_name == 'release' && !github.event.release.prerelease && "
        "needs.check-latest-release.outputs.is_latest == 'true' && "
        "needs.get-prefect-aws-version.outputs.PREFECT_AWS_FINAL_VERSION != ''"
    )


def test_helm_requires_latest_3x_release():
    jobs = yaml.safe_load(
        (REPOSITORY_ROOT / ".github/workflows/helm-chart-release.yaml").read_text()
    )["jobs"]
    check = jobs["check-latest-release"]
    assert check["if"] == "startsWith(github.ref, 'refs/tags/3.')"
    assert check["uses"] == "./.github/workflows/check-latest-release.yaml"
    dispatch = jobs["create_helm_release"]
    assert dispatch["needs"] == "check-latest-release"
    assert dispatch["if"] == "needs.check-latest-release.outputs.is_latest == 'true'"


@pytest.fixture(params=RELEASE_WORKFLOWS)
def prerelease_tag_validation_step(
    request: pytest.FixtureRequest,
) -> dict[str, Any]:
    workflow = yaml.safe_load((REPOSITORY_ROOT / request.param).read_text())

    for job in workflow["jobs"].values():
        for step in job.get("steps", []):
            if step.get("name") == "Validate Prerelease Tag":
                return step

    pytest.fail(f"Validate Prerelease Tag step not found in {request.param}")


def run_validation_step(
    step: dict[str, Any], github_ref: str, working_directory: Path
) -> subprocess.CompletedProcess[str]:
    environment = os.environ.copy()
    environment["GITHUB_REF"] = github_ref
    for name, value in step.get("env", {}).items():
        environment[name] = str(value).replace("${{ github.ref }}", github_ref)

    script = step["run"].replace("${{ github.ref }}", github_ref)
    return subprocess.run(
        ["bash", "--noprofile", "--norc", "-e", "-o", "pipefail", "-c", script],
        cwd=working_directory,
        env=environment,
        capture_output=True,
        check=False,
        text=True,
    )


def test_prerelease_tag_validation_accepts_valid_tag(
    prerelease_tag_validation_step: dict[str, Any], tmp_path: Path
):
    result = run_validation_step(
        prerelease_tag_validation_step, "refs/tags/3.0.0rc1", tmp_path
    )

    assert result.returncode == 0, result.stderr


def test_prerelease_tag_validation_does_not_execute_ref(
    prerelease_tag_validation_step: dict[str, Any], tmp_path: Path
):
    malicious_ref = "refs/tags/3.0.0a;touch${IFS}injected"
    subprocess.run(["git", "check-ref-format", malicious_ref], check=True)

    result = run_validation_step(
        prerelease_tag_validation_step, malicious_ref, tmp_path
    )

    assert result.returncode == 1
    assert not (tmp_path / "injected").exists()


@pytest.mark.parametrize(
    ("release_tag", "build_sdist"),
    [
        ("3.8.7.dev1", False),
        ("3.8.7.dev12", False),
        ("3.8.7", True),
        ("3.8.7rc1", True),
        ("3.8.7a1", True),
        ("3.8.7b1", True),
        ("", True),  # Manual workflow dispatch has no release tag.
        ("3.8.7.dev1;touch injected", True),
    ],
)
def test_python_package_build_selects_release_distributions(
    release_tag: str, build_sdist: bool, tmp_path: Path
):
    workflow = yaml.safe_load(
        (REPOSITORY_ROOT / ".github/workflows/python-package.yaml").read_text()
    )
    step = next(
        step
        for step in workflow["jobs"]["build-pypi-dists"]["steps"]
        if "PREFECT_REQUIRE_PACKAGED_UI_BUNDLES" in step.get("env", {})
    )
    uv = tmp_path / "uv"
    uv.write_text('#!/bin/sh\nprintf "%s\\n" "$@" > build-args\n')
    uv.chmod(0o755)
    environment = os.environ.copy()
    environment["PATH"] = f"{tmp_path}{os.pathsep}{environment['PATH']}"
    for name, value in step["env"].items():
        environment[name] = str(value).replace(
            "${{ github.event.release.tag_name }}", release_tag
        )

    result = subprocess.run(
        ["bash", "--noprofile", "--norc", "-e", "-o", "pipefail", "-c", step["run"]],
        cwd=tmp_path,
        env=environment,
        capture_output=True,
        check=False,
        text=True,
    )

    assert result.returncode == 0, result.stderr
    arguments = (tmp_path / "build-args").read_text().splitlines()
    assert arguments[0] == "build"
    assert "--wheel" in arguments
    assert ("--sdist" in arguments) == build_sdist
    assert not (tmp_path / "injected").exists()
