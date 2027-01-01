#!/usr/bin/env python3
"""
Fail when the docs link to a URL that only works through a redirect.

Redirected links still resolve in a browser, but the docs' llms.txt and
llms-full.txt hand page text to coding agents as-is, so every old path an
agent reads (for example /v3/develop/write-tasks) is one it may copy into code,
answers or follow-up fetches. Linking to the current page keeps that text in
step with the sitemap.

USAGE:
======
Run from the repository root:
    python scripts/check_docs_redirected_links.py

It reads the `redirects` in docs/docs.json and checks the links in
docs/**/*.mdx, the example sources in examples/*.py (which generate the example
pages) and the root README.md. Each link whose path is a redirect source is
printed with the page it redirects to, and the script exits 1.
"""

import json
import re
import sys
from pathlib import Path

DOCS_DIR = Path("docs")
DOCS_URL = "https://www.prefect.io/docs"

# Matches a docs path in a Markdown link, a reference-style link definition
# (`[old]: /v3/...` or `[old]:\n  /v3/...`), an href, or an absolute docs URL.
# The whole file is scanned at once, so a link whose destination starts on the
# next line (`[text](\n/v3/...)`) is matched too.
LINK_PATTERN = re.compile(
    r"(?:\]\(\s*<?|^[ \t]*\[[^\]\n]+\]:[ \t]*(?:\r?\n[ \t]*)?<?|href=[\"']|"
    + re.escape(DOCS_URL)
    + r")(/[A-Za-z0-9_\-][A-Za-z0-9_./\-]*)",
    re.MULTILINE,
)


# A wildcard redirect: the source prefix, the destination, and whether the
# destination carries `:slug*` (so the matched rest of the path is appended).
PrefixRedirect = tuple[str, str, bool]


def load_redirects(docs_json: Path) -> tuple[dict[str, str], list[PrefixRedirect]]:
    """Return exact redirects and wildcard (`:slug*`) prefix redirects."""
    config = json.loads(docs_json.read_text())
    exact: dict[str, str] = {}
    prefixes: list[PrefixRedirect] = []
    for redirect in config.get("redirects", []):
        # A few sources in docs.json are written without the leading slash
        # (e.g. "v3/manage/cloud/connect-to-cloud"); links always have one.
        source = "/" + redirect["source"].strip("/")
        destination = redirect["destination"]
        if source.endswith("/:slug*"):
            prefixes.append(
                (
                    source.removesuffix(":slug*"),
                    destination.removesuffix(":slug*"),
                    destination.endswith(":slug*"),
                )
            )
        elif ":" not in source:
            exact[source] = destination
    return exact, prefixes


def find_redirected_links(
    paths: list[Path],
    exact: dict[str, str],
    prefixes: list[PrefixRedirect],
) -> list[tuple[Path, int, str, str]]:
    problems: list[tuple[Path, int, str, str]] = []
    for path in paths:
        text = path.read_text()
        for match in LINK_PATTERN.finditer(text):
            line_number = text.count("\n", 0, match.start(1)) + 1
            # A bare URL can end a sentence, so trailing punctuation is not
            # part of the path.
            link = match.group(1).rstrip(".,;:").rstrip("/").removesuffix(".mdx")
            if link in exact:
                problems.append((path, line_number, link, exact[link]))
                continue
            for source, destination, keeps_rest in prefixes:
                if link.startswith(source):
                    if keeps_rest:
                        destination += link[len(source) :]
                    problems.append((path, line_number, link, destination))
                    break
    return problems


def files_to_check(root: Path) -> list[Path]:
    """The docs pages, the example sources and the root README."""
    paths = sorted((root / DOCS_DIR).rglob("*.mdx"))
    paths += sorted((root / "examples").glob("*.py"))
    readme = root / "README.md"
    if readme.exists():
        paths.append(readme)
    return paths


def main(root: Path = Path(".")) -> int:
    exact, prefixes = load_redirects(root / DOCS_DIR / "docs.json")
    problems = find_redirected_links(files_to_check(root), exact, prefixes)

    for path, line_number, link, destination in problems:
        print(f"{path}:{line_number}: {link} redirects to {destination}")

    if problems:
        print(
            f"\n{len(problems)} link(s) point at redirected URLs. "
            "Link to the destination page instead, and check that any #anchor "
            "still exists there."
        )
        return 1
    print("No links to redirected URLs.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
