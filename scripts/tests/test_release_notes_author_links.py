"""Bot authors in generated release notes link to their GitHub App pages."""

import importlib.util
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


def load(name: str):
    spec = importlib.util.spec_from_file_location(name, ROOT / f"scripts/{name}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


oss_notes = load("prepare_release_notes")
integration_notes = load("prepare_integration_release_notes")


class IntegrationAuthorLinkTests(unittest.TestCase):
    def test_user_links_to_profile(self):
        self.assertEqual(
            integration_notes.format_author_link("desertaxle"),
            "[@desertaxle](https://github.com/desertaxle)",
        )

    def test_bot_links_to_app_page(self):
        self.assertEqual(
            integration_notes.format_author_link("app/devin-ai-integration"),
            "[@devin-ai-integration](https://github.com/apps/devin-ai-integration)",
        )


class OssReleaseNotesAuthorLinkTests(unittest.TestCase):
    def format(self, body: str) -> str:
        return oss_notes.format_release_notes({"body": body}, "3.9.1")

    def test_user_links_to_profile(self):
        self.assertIn(
            "by [@desertaxle](https://github.com/desertaxle) in",
            self.format("* Fix a bug by @desertaxle in #1"),
        )

    def test_bot_links_to_app_page(self):
        self.assertIn(
            "by [@dependabot](https://github.com/apps/dependabot)[bot] in",
            self.format("* Bump a dep by @dependabot[bot] in #1"),
        )


if __name__ == "__main__":
    unittest.main()
