import os
import subprocess
from pathlib import Path

INSTALL_SCRIPT = Path(__file__).resolve().parents[1] / "install-dependencies.sh"


def run_install(
    tmp_path: Path,
    mode: str,
    prefect_aws_version: str = "0.8.4",
    reported_missing_version: str | None = None,
) -> tuple[subprocess.CompletedProcess[str], Path, Path, Path]:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    args_dir = tmp_path / "args"
    args_dir.mkdir()
    calls_file = tmp_path / "calls"
    sleep_file = tmp_path / "sleeps"

    uv = bin_dir / "uv"
    uv.write_text(
        """#!/bin/sh
set -eu
count=0
if [ -f "$UV_CALLS_FILE" ]; then
    count=$(cat "$UV_CALLS_FILE")
fi
count=$((count + 1))
printf '%s' "$count" > "$UV_CALLS_FILE"
printf '%s\\n' "$@" > "$UV_ARGS_DIR/call-$count"
case "$UV_MODE:$count" in
    transient:1|missing:*|normalized:1|mismatched:1)
        echo 'error: No solution found when resolving dependencies' >&2
        printf '  cause: Because there is no version of prefect-aws==%s and you require prefect-aws==%s, requirements are unsatisfiable.\n' \\
            "$UV_MISSING_VERSION" "$UV_REQUESTED_VERSION" >&2
        exit 1
        ;;
    dependency:*)
        echo 'error: dependency conflict' >&2
        exit 42
        ;;
    *)
        echo 'Installed successfully'
        exit 0
        ;;
esac
""",
        encoding="utf-8",
    )
    uv.chmod(0o755)

    sleep = bin_dir / "sleep"
    sleep.write_text(
        '#!/bin/sh\nprintf \'%s\\n\' "$1" >> "$UV_SLEEP_FILE"\n',
        encoding="utf-8",
    )
    sleep.chmod(0o755)

    env = os.environ.copy()
    env.update(
        {
            "PATH": f"{bin_dir}{os.pathsep}{env['PATH']}",
            "UV_MODE": mode,
            "UV_REQUESTED_VERSION": prefect_aws_version,
            "UV_MISSING_VERSION": reported_missing_version or prefect_aws_version,
            "UV_CALLS_FILE": str(calls_file),
            "UV_ARGS_DIR": str(args_dir),
            "UV_SLEEP_FILE": str(sleep_file),
        }
    )
    result = subprocess.run(
        [str(INSTALL_SCRIPT), "3.9.8", prefect_aws_version],
        capture_output=True,
        check=False,
        env=env,
        text=True,
    )
    return result, calls_file, args_dir, sleep_file


def test_retries_missing_version_and_refreshes_package_metadata(tmp_path: Path) -> None:
    result, calls_file, args_dir, sleep_file = run_install(tmp_path, "transient")

    assert result.returncode == 0
    assert calls_file.read_text(encoding="utf-8") == "2"
    assert (args_dir / "call-2").read_text(encoding="utf-8").splitlines()[:4] == [
        "pip",
        "install",
        "--refresh-package",
        "prefect-aws",
    ]
    assert sleep_file.read_text(encoding="utf-8") == "15\n"


def test_retries_v_prefixed_version_when_uv_reports_normalized_version(
    tmp_path: Path,
) -> None:
    result, calls_file, args_dir, sleep_file = run_install(
        tmp_path,
        "normalized",
        prefect_aws_version="v0.8.4",
        reported_missing_version="0.8.4",
    )

    assert result.returncode == 0
    assert calls_file.read_text(encoding="utf-8") == "2"
    for call in ("call-1", "call-2"):
        assert (
            "prefect-aws==v0.8.4"
            in (args_dir / call).read_text(encoding="utf-8").splitlines()
        )
    assert (args_dir / "call-2").read_text(encoding="utf-8").splitlines()[:4] == [
        "pip",
        "install",
        "--refresh-package",
        "prefect-aws",
    ]
    assert sleep_file.read_text(encoding="utf-8") == "15\n"


def test_does_not_retry_other_dependency_errors(tmp_path: Path) -> None:
    result, calls_file, _, sleep_file = run_install(tmp_path, "dependency")

    assert result.returncode == 42
    assert calls_file.read_text(encoding="utf-8") == "1"
    assert not sleep_file.exists()


def test_does_not_retry_when_uv_reports_a_different_missing_version(
    tmp_path: Path,
) -> None:
    result, calls_file, _, sleep_file = run_install(
        tmp_path, "mismatched", reported_missing_version="0.8.5"
    )

    assert result.returncode == 1
    assert calls_file.read_text(encoding="utf-8") == "1"
    assert not sleep_file.exists()


def test_does_not_retry_when_reported_version_extends_pinned_version(
    tmp_path: Path,
) -> None:
    result, calls_file, _, sleep_file = run_install(
        tmp_path, "mismatched", reported_missing_version="0.8.40"
    )

    assert result.returncode == 1
    assert calls_file.read_text(encoding="utf-8") == "1"
    assert not sleep_file.exists()


def test_fails_after_bounded_retries_when_version_remains_missing(
    tmp_path: Path,
) -> None:
    result, calls_file, args_dir, sleep_file = run_install(tmp_path, "missing")

    assert result.returncode == 1
    assert calls_file.read_text(encoding="utf-8") == "5"
    assert sleep_file.read_text(encoding="utf-8").splitlines() == [
        "15",
        "30",
        "60",
        "120",
    ]
    assert (args_dir / "call-5").read_text(encoding="utf-8").splitlines()[:4] == [
        "pip",
        "install",
        "--refresh-package",
        "prefect-aws",
    ]
