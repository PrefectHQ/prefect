"""Tests for scripts/check_docs_redirected_links.py"""

import json
import runpy
from collections.abc import Callable
from pathlib import Path

import pytest

OLD_URL = "https://www.prefect.io/docs/v3/develop/write-tasks"


@pytest.fixture(scope="module")
def check(tests_dir: Path) -> Callable[[Path], int]:
    script = tests_dir.parent / "scripts" / "check_docs_redirected_links.py"
    return runpy.run_path(str(script))["main"]


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    """A minimal repo with one redirect and clean docs, examples and README."""
    (tmp_path / "docs").mkdir()
    (tmp_path / "docs" / "docs.json").write_text(
        json.dumps(
            {
                "redirects": [
                    {
                        "source": "/v3/develop/write-tasks",
                        "destination": "/v3/how-to-guides/workflows/write-and-run",
                    }
                ]
            }
        )
    )
    (tmp_path / "docs" / "page.mdx").write_text("See [tasks](/v3/concepts/tasks).\n")
    (tmp_path / "examples").mkdir()
    (tmp_path / "examples" / "example.py").write_text("# Nothing to see\n")
    (tmp_path / "README.md").write_text(
        "Read the [docs](https://www.prefect.io/docs).\n"
    )
    return tmp_path


def test_passes_when_no_link_is_redirected(check: Callable[[Path], int], repo: Path):
    assert check(repo) == 0


def test_flags_redirected_link_in_docs_page(
    check: Callable[[Path], int], repo: Path, capsys: pytest.CaptureFixture[str]
):
    (repo / "docs" / "page.mdx").write_text(f"See [tasks]({OLD_URL}).\n")

    assert check(repo) == 1
    assert "/v3/how-to-guides/workflows/write-and-run" in capsys.readouterr().out


def test_flags_redirected_link_in_root_readme(
    check: Callable[[Path], int], repo: Path, capsys: pytest.CaptureFixture[str]
):
    (repo / "README.md").write_text(
        f"- [Retries]({OLD_URL}#retries?utm_source=oss&utm_medium=oss)\n"
    )

    assert check(repo) == 1
    assert "README.md:1" in capsys.readouterr().out


def test_flags_redirected_link_in_example_source(
    check: Callable[[Path], int], repo: Path
):
    (repo / "examples" / "example.py").write_text(f"# [tasks]({OLD_URL})\n")

    assert check(repo) == 1


def test_matches_redirect_sources_written_without_leading_slash(
    check: Callable[[Path], int], repo: Path
):
    config = json.loads((repo / "docs" / "docs.json").read_text())
    config["redirects"].append(
        {
            "source": "v3/manage/cloud/connect-to-cloud",
            "destination": "/v3/how-to-guides/cloud/connect-to-cloud",
        }
    )
    (repo / "docs" / "docs.json").write_text(json.dumps(config))
    (repo / "docs" / "page.mdx").write_text(
        "See [Cloud](/v3/manage/cloud/connect-to-cloud/).\n"
    )

    assert check(repo) == 1


def test_ignores_punctuation_after_a_bare_url(check: Callable[[Path], int], repo: Path):
    (repo / "README.md").write_text(f"Learn more at {OLD_URL}.\n")

    assert check(repo) == 1


def test_reports_fixed_destination_for_wildcard_redirect(
    check: Callable[[Path], int], repo: Path, capsys: pytest.CaptureFixture[str]
):
    config = json.loads((repo / "docs" / "docs.json").read_text())
    config["redirects"] += [
        {"source": "/api-ref/prefect/:slug*", "destination": "/v3/api-ref/python"},
        {"source": "/latest/:slug*", "destination": "/v3/:slug*"},
    ]
    (repo / "docs" / "docs.json").write_text(json.dumps(config))
    (repo / "docs" / "page.mdx").write_text(
        "See [blocks](/api-ref/prefect/blocks) and [flows](/latest/concepts/flows).\n"
    )

    assert check(repo) == 1
    out = capsys.readouterr().out
    assert "/api-ref/prefect/blocks redirects to /v3/api-ref/python\n" in out
    assert "/latest/concepts/flows redirects to /v3/concepts/flows\n" in out


def test_flags_reference_style_link_definition(
    check: Callable[[Path], int], repo: Path
):
    (repo / "docs" / "page.mdx").write_text(
        "See [tasks][old].\n\n[old]: /v3/develop/write-tasks\n"
    )

    assert check(repo) == 1


def test_flags_link_destination_on_the_next_line(
    check: Callable[[Path], int], repo: Path, capsys: pytest.CaptureFixture[str]
):
    (repo / "docs" / "page.mdx").write_text(
        "Intro.\nSee the [tasks guide](\n/v3/develop/write-tasks) for more.\n"
    )

    assert check(repo) == 1
    assert "page.mdx:3:" in capsys.readouterr().out


def test_flags_reference_style_link_definition_on_the_next_line(
    check: Callable[[Path], int], repo: Path, capsys: pytest.CaptureFixture[str]
):
    (repo / "docs" / "page.mdx").write_text(
        "[Tasks][guide]\n\n[guide]:\n  /v3/develop/write-tasks\n"
    )

    assert check(repo) == 1
    out = capsys.readouterr().out
    assert "page.mdx:4:" in out
    assert "/v3/how-to-guides/workflows/write-and-run" in out


def test_ignores_url_after_blank_line_following_reference_label(
    check: Callable[[Path], int], repo: Path
):
    (repo / "docs" / "page.mdx").write_text(
        "[guide]:\n\n/v3/develop/write-tasks\n\n[other]:\n  \n  /v3/develop/write-tasks\n"
    )

    assert check(repo) == 0
