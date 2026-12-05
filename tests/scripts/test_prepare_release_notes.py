"""Tests for scripts/prepare_release_notes.py"""

import runpy
from collections.abc import Callable
from pathlib import Path

import pytest


@pytest.fixture(scope="module")
def update_description_version_range(tests_dir: Path) -> Callable[[str, str], str]:
    script = tests_dir.parent / "scripts" / "prepare_release_notes.py"
    return runpy.run_path(str(script))["update_description_version_range"]


def page(description: str, *versions: str) -> str:
    releases = "\n\n---\n\n".join(f"## {v} - Title\n\nNotes." for v in versions)
    return f"---\ntitle: 3.9\ndescription: {description}\n---\n\n{releases}\n"


def test_extends_range_when_a_patch_is_added(
    update_description_version_range: Callable[[str, str], str],
):
    content = page(
        "Release notes for Prefect 3.9.0 and 3.9.1, including Python 3.15 support.",
        "3.9.2",
        "3.9.1",
        "3.9.0",
    )

    updated = update_description_version_range(content, "3.9")

    assert (
        "description: Release notes for Prefect 3.9.0 through 3.9.2, "
        "including Python 3.15 support." in updated
    )


def test_uses_and_for_two_releases(
    update_description_version_range: Callable[[str, str], str],
):
    content = page(
        "Release notes for Prefect 3.9.0, with highlights.", "3.9.1", "3.9.0"
    )

    updated = update_description_version_range(content, "3.9")

    assert (
        "description: Release notes for Prefect 3.9.0 and 3.9.1, with highlights."
        in updated
    )


def test_orders_versions_numerically(
    update_description_version_range: Callable[[str, str], str],
):
    content = page(
        "Release notes for Prefect 3.4.0 through 3.4.9.",
        "3.4.10",
        "3.4.9",
        "3.4.0",
    )

    updated = update_description_version_range(content, "3.4")

    assert "Release notes for Prefect 3.4.0 through 3.4.10." in updated


def test_leaves_custom_descriptions_alone(
    update_description_version_range: Callable[[str, str], str],
):
    content = page("Everything that shipped in the 3.9 line.", "3.9.1", "3.9.0")

    assert update_description_version_range(content, "3.9") == content


def test_adds_description_when_missing(
    update_description_version_range: Callable[[str, str], str],
):
    content = "---\ntitle: 3.10\n---\n\n## 3.10.0 - First\n\nNotes.\n"

    updated = update_description_version_range(content, "3.10")

    assert updated.startswith(
        "---\ntitle: 3.10\ndescription: Release notes for Prefect 3.10.0.\n---\n"
    )


def test_ignores_versions_mentioned_in_the_body(
    update_description_version_range: Callable[[str, str], str],
):
    content = (
        page("Release notes for Prefect 3.9.0.", "3.9.0") + "\nSee ## 3.9.9 soon.\n"
    )

    updated = update_description_version_range(content, "3.9")

    assert "description: Release notes for Prefect 3.9.0." in updated


def test_ignores_release_like_headings_in_code_blocks(
    update_description_version_range: Callable[[str, str], str],
):
    content = page("Release notes for Prefect 3.9.0 and 3.9.1.", "3.9.1", "3.9.0")
    content += "\n```markdown\n## 3.9.99 - Example from a PR description\n```\n"

    updated = update_description_version_range(content, "3.9")

    assert "description: Release notes for Prefect 3.9.0 and 3.9.1." in updated


def test_nested_shorter_fence_does_not_close_outer_fence(
    update_description_version_range: Callable[[str, str], str],
):
    content = page("Release notes for Prefect 3.9.0 and 3.9.1.", "3.9.1", "3.9.0")
    content += (
        "\n````markdown\n```\n## 3.9.98 - Quoted\n```\n## 3.9.99 - Quoted\n````\n"
    )

    updated = update_description_version_range(content, "3.9")

    assert "description: Release notes for Prefect 3.9.0 and 3.9.1." in updated
