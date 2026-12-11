from __future__ import annotations

import importlib.util
from pathlib import Path
from types import ModuleType

import pytest


def _load_write_build_info_module() -> ModuleType:
    module_path = Path(__file__).resolve().parents[1] / "tools" / "write_build_info.py"
    spec = importlib.util.spec_from_file_location("write_build_info", module_path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_write_build_info_writes_inside_project_dir(tmp_path: Path):
    module = _load_write_build_info_module()
    project_dir = tmp_path / "project"
    (project_dir / "src" / "prefect").mkdir(parents=True)

    module.write_build_info(
        project_dir,
        {"version": "3.0.0", "build_date": "2026-01-01T00:00:00+00:00"},
        {"path": "src/prefect/_version.py"},
    )

    version_file = project_dir / "src" / "prefect" / "_version.py"
    analytics_file = (
        project_dir / "src" / "prefect" / "_internal" / "analytics" / "_config.py"
    )
    assert version_file.exists()
    assert '__version__ = "3.0.0"' in version_file.read_text()
    assert analytics_file.exists()
    assert "AMPLITUDE_API_KEY =" in analytics_file.read_text()


def test_write_build_info_rejects_traversal_path(tmp_path: Path):
    module = _load_write_build_info_module()
    project_dir = tmp_path / "project"
    project_dir.mkdir()
    outside_file = tmp_path / "outside.py"
    outside_file.write_text("original")

    with pytest.raises(ValueError, match="Build info path must resolve inside"):
        module.write_build_info(
            project_dir,
            {"version": "3.0.0"},
            {"path": "../outside.py"},
        )

    assert outside_file.read_text() == "original"


def test_write_build_info_rejects_symlink_outside_project_dir(tmp_path: Path):
    module = _load_write_build_info_module()
    project_dir = tmp_path / "project"
    (project_dir / "src" / "prefect").mkdir(parents=True)
    outside_file = tmp_path / "outside.py"
    outside_file.write_text("original")
    (project_dir / "src" / "prefect" / "_version.py").symlink_to(outside_file)

    with pytest.raises(ValueError, match="Build info path must resolve inside"):
        module.write_build_info(
            project_dir,
            {"version": "3.0.0"},
            {"path": "src/prefect/_version.py"},
        )

    assert outside_file.read_text() == "original"


def test_write_analytics_config_rejects_symlink_outside_project_dir(
    tmp_path: Path,
):
    module = _load_write_build_info_module()
    project_dir = tmp_path / "project"
    analytics_dir = project_dir / "src" / "prefect" / "_internal" / "analytics"
    analytics_dir.mkdir(parents=True)
    outside_file = tmp_path / "outside_config.py"
    outside_file.write_text("original")
    (analytics_dir / "_config.py").symlink_to(outside_file)

    with pytest.raises(ValueError, match="Analytics config path must resolve inside"):
        module._write_analytics_config(project_dir)

    assert outside_file.read_text() == "original"
