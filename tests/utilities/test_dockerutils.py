import os
import subprocess
import sys
from pathlib import Path
from typing import Optional
from unittest.mock import patch

import pytest

from prefect import __version_info__
from prefect.utilities.dockerutils import (
    SUPPORTED_IMAGE_PYTHON_VERSIONS,
    BuildError,
    ImageBuilder,
    _clamp_to_supported_image_python_version,
    _is_transient_build_error,
    build_image,
    get_prefect_image_name,
)

# Get the short SHA from git, with fallback to version info
try:
    COMMIT_SHA = (
        subprocess.check_output(["git", "rev-parse", "--short=7", "HEAD"])
        .decode("utf-8")
        .strip()
    )
except Exception:
    COMMIT_SHA = __version_info__["full-revisionid"][:7]

PYTHON_VERSION = f"{sys.version_info.major}.{sys.version_info.minor}"


@pytest.mark.parametrize(
    "prefect_version, python_version, flavor, expected",
    [
        (
            None,
            None,
            None,
            f"prefecthq/prefect-dev:sha-{COMMIT_SHA}-python{PYTHON_VERSION}",
        ),
        (None, "3.9", None, f"prefecthq/prefect-dev:sha-{COMMIT_SHA}-python3.9"),
        (None, "3.10", None, f"prefecthq/prefect-dev:sha-{COMMIT_SHA}-python3.10"),
        (None, "3.11", None, f"prefecthq/prefect-dev:sha-{COMMIT_SHA}-python3.11"),
        (None, "3.12", None, f"prefecthq/prefect-dev:sha-{COMMIT_SHA}-python3.12"),
        (
            None,
            None,
            "conda",
            f"prefecthq/prefect-dev:sha-{COMMIT_SHA}-python{PYTHON_VERSION}-conda",
        ),
        ("3.0.0", None, None, f"prefecthq/prefect:3.0.0-python{PYTHON_VERSION}"),
        (
            f"3.0.0+1.g{COMMIT_SHA}",
            None,
            None,
            f"prefecthq/prefect-dev:sha-{COMMIT_SHA}-python{PYTHON_VERSION}",
        ),
    ],
)
def test_get_prefect_image_name(
    prefect_version: Optional[str],
    python_version: Optional[str],
    flavor: Optional[str],
    expected: str,
):
    assert get_prefect_image_name(prefect_version, python_version, flavor) == expected


@pytest.mark.parametrize(
    "prefect_version, expected",
    [
        # Test that production versions preserve development version info
        ("3.0.0.dev0", f"prefecthq/prefect:3.0.0.dev0-python{PYTHON_VERSION}"),
        ("3.0.0a1", f"prefecthq/prefect:3.0.0a1-python{PYTHON_VERSION}"),
        ("3.0.0b1", f"prefecthq/prefect:3.0.0b1-python{PYTHON_VERSION}"),
        ("3.0.0rc1", f"prefecthq/prefect:3.0.0rc1-python{PYTHON_VERSION}"),
        # Test that local versions still use SHA tagging
        (
            f"3.0.0.dev0+1.g{COMMIT_SHA}",
            f"prefecthq/prefect-dev:sha-{COMMIT_SHA}-python{PYTHON_VERSION}",
        ),
        (
            f"3.0.0a1+1.g{COMMIT_SHA}",
            f"prefecthq/prefect-dev:sha-{COMMIT_SHA}-python{PYTHON_VERSION}",
        ),
        # Test stable versions remain unchanged
        ("3.0.0", f"prefecthq/prefect:3.0.0-python{PYTHON_VERSION}"),
        ("2.17.1", f"prefecthq/prefect:2.17.1-python{PYTHON_VERSION}"),
    ],
)
def test_get_prefect_image_name_preserves_dev_version_info(
    prefect_version: str, expected: str
):
    """Test that production builds preserve dev version info instead of stripping it."""
    assert get_prefect_image_name(prefect_version) == expected


@pytest.mark.parametrize(
    "prefect_version, expected",
    [
        ("3.9.8", f"prefecthq/prefect:3.9.8-python{PYTHON_VERSION}"),
        (
            "3.9.8+1.gabcdef1",
            f"prefecthq/prefect-dev:sha-{__version_info__['full-revisionid'][:7]}-python{PYTHON_VERSION}",
        ),
    ],
)
def test_get_prefect_image_name_no_stderr_outside_git_repo(
    tmp_path: Path, prefect_version: str, expected: str
):
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            (
                "from prefect.utilities.dockerutils import get_prefect_image_name; "
                f"print(get_prefect_image_name(prefect_version={prefect_version!r}))"
            ),
        ],
        cwd=tmp_path,
        env={**os.environ, "GIT_DIR": str(tmp_path / "nonexistent-git-dir")},
        capture_output=True,
        text=True,
        check=True,
    )
    assert result.stderr == ""
    assert result.stdout.strip() == expected


def test_get_prefect_image_name_prod_build_does_not_invoke_git():
    with patch("prefect.utilities.dockerutils.subprocess.check_output") as mock_git:
        image = get_prefect_image_name("3.9.8")

    mock_git.assert_not_called()
    assert image == f"prefecthq/prefect:3.9.8-python{PYTHON_VERSION}"


@pytest.mark.parametrize("supported", SUPPORTED_IMAGE_PYTHON_VERSIONS)
def test_clamp_supported_python_version_passes_through(supported: str):
    assert _clamp_to_supported_image_python_version(supported) == supported


def test_clamp_future_python_version_warns_and_clamps_to_newest():
    newest = SUPPORTED_IMAGE_PYTHON_VERSIONS[-1]
    with pytest.warns(UserWarning, match="No Prefect image is published"):
        assert _clamp_to_supported_image_python_version("3.99") == newest


def test_get_prefect_image_name_clamps_auto_detected_future_python():
    newest = SUPPORTED_IMAGE_PYTHON_VERSIONS[-1]
    with (
        patch(
            "prefect.utilities.dockerutils.python_version_minor", return_value="3.99"
        ),
        pytest.warns(UserWarning, match="No Prefect image is published"),
    ):
        image = get_prefect_image_name("3.9.8")
    assert image == f"prefecthq/prefect:3.9.8-python{newest}"


def test_get_prefect_image_name_explicit_python_version_is_not_clamped():
    # Explicit requests are honored as-is, even outside the current matrix,
    # so historical Prefect/Python pairings keep working.
    assert (
        get_prefect_image_name("3.9.8", python_version="3.99")
        == "prefecthq/prefect:3.9.8-python3.99"
    )


def test_get_prefect_image_name_dev_build_suppresses_git_stderr_and_falls_back():
    with patch(
        "prefect.utilities.dockerutils.subprocess.check_output",
        side_effect=subprocess.CalledProcessError(128, "git"),
    ) as mock_git:
        image = get_prefect_image_name("3.9.8+1.gabcdef1")

    mock_git.assert_called_once_with(
        ["git", "rev-parse", "--short=7", "HEAD"],
        stderr=subprocess.DEVNULL,
    )
    expected_sha = __version_info__["full-revisionid"][:7]
    assert image == f"prefecthq/prefect-dev:sha-{expected_sha}-python{PYTHON_VERSION}"


NON_ASCII_TEXT = "print('emoji \U0001f525')\n"

# Runs the child interpreter with an ASCII default encoding, the same failure mode
# as a cp936/cp1252 Windows host
ASCII_LOCALE_ENV = {
    "LC_ALL": "C",
    "LANG": "C",
    "PYTHONUTF8": "0",
    "PYTHONCOERCECLOCALE": "0",
}

ASSERT_ASCII_LOCALE = """
import codecs, locale
assert codecs.lookup(locale.getpreferredencoding(False)).name != "utf-8"
"""


def run_under_ascii_locale(script: str, *args: str) -> None:
    result = subprocess.run(
        [sys.executable, "-c", ASSERT_ASCII_LOCALE + script, *args],
        env={**os.environ, **ASCII_LOCALE_ENV},
        capture_output=True,
        text=True,
        errors="replace",
    )
    assert result.returncode == 0, result.stderr


class TestImageBuilderEncoding:
    def test_write_text_writes_utf8(self, tmp_path: Path):
        builder = ImageBuilder(base_image="python:3.12", context=tmp_path)
        builder.write_text(NON_ASCII_TEXT, "app.py")

        (written,) = tmp_path.iterdir()
        assert written.read_bytes() == NON_ASCII_TEXT.encode("utf-8")

    @pytest.mark.skipif(
        sys.platform == "win32", reason="Locale environment variables are POSIX-only"
    )
    def test_write_text_writes_utf8_under_ascii_locale(self, tmp_path: Path):
        run_under_ascii_locale(
            """
import sys
from pathlib import Path
from prefect.utilities.dockerutils import ImageBuilder

builder = ImageBuilder(base_image="python:3.12", context=Path(sys.argv[1]))
builder.write_text("print('emoji \\U0001f525')\\n", "app.py")
""",
            str(tmp_path),
        )

        (written,) = tmp_path.iterdir()
        assert written.read_bytes() == NON_ASCII_TEXT.encode("utf-8")

    @pytest.mark.skipif(
        sys.platform == "win32", reason="Locale environment variables are POSIX-only"
    )
    def test_build_writes_utf8_dockerfile_under_ascii_locale(self, tmp_path: Path):
        output = tmp_path / "Dockerfile.captured"
        run_under_ascii_locale(
            """
import sys
from pathlib import Path
from unittest import mock
from prefect.utilities.dockerutils import ImageBuilder

captured = {}

def fake_build_image(context, **kwargs):
    captured["dockerfile"] = (context / "Dockerfile").read_bytes()
    return "image-id"

with mock.patch("prefect.utilities.dockerutils.build_image", fake_build_image):
    with ImageBuilder("python:3.12") as builder:
        builder.add_line("LABEL description=\\"\\U0001f525\\"")
        builder.build()

Path(sys.argv[1]).write_bytes(captured["dockerfile"])
""",
            str(output),
        )

        assert output.read_bytes() == (
            'FROM python:3.12\nLABEL description="\U0001f525"\n'.encode("utf-8")
        )


@pytest.mark.parametrize(
    "error_message, expected",
    [
        ("500 Internal Server Error", True),
        ("502 Bad Gateway", True),
        ("503 Service Unavailable", True),
        (
            (
                'unknown: failed to resolve reference "docker.io/prefecthq/prefect:3-latest": '
                "failed to authorize: failed to fetch oauth token: unexpected status from POST "
                "request to https://auth.docker.io/token: 504 Gateway Timeout"
            ),
            True,
        ),
        ("i/o timeout", True),
        ("TLS handshake timeout", True),
        ("connection reset by peer", True),
        ("context deadline exceeded", True),
        ("Dockerfile parse error on line 1", False),
    ],
)
def test_is_transient_build_error(error_message: str, expected: bool):
    assert _is_transient_build_error(error_message) is expected


def test_build_image_retries_on_504_gateway_timeout(tmp_path: Path):
    error_message = (
        'unknown: failed to resolve reference "docker.io/prefecthq/prefect:3-latest": '
        "failed to authorize: failed to fetch oauth token: unexpected status from POST "
        "request to https://auth.docker.io/token: 504 Gateway Timeout"
    )
    with (
        patch(
            "prefect.utilities.dockerutils._build_image_once",
            side_effect=[BuildError(error_message), "sha256:abc123"],
        ) as mock_build_once,
        patch("prefect.utilities.dockerutils.time.sleep") as mock_sleep,
    ):
        image_id = build_image(tmp_path)

    assert image_id == "sha256:abc123"
    assert mock_build_once.call_count == 2
    mock_sleep.assert_called_once_with(2)


def test_build_image_does_not_retry_non_transient_error(tmp_path: Path):
    with (
        patch(
            "prefect.utilities.dockerutils._build_image_once",
            side_effect=BuildError("Dockerfile parse error"),
        ) as mock_build_once,
        patch("prefect.utilities.dockerutils.time.sleep") as mock_sleep,
        pytest.raises(BuildError, match="Dockerfile parse error"),
    ):
        build_image(tmp_path)

    assert mock_build_once.call_count == 1
    mock_sleep.assert_not_called()
