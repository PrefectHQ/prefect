"""Regression tests for UTF-8 file handling in deploy and project configuration."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path
from unittest.mock import patch

import pytest
from rich.console import Console

from prefect.bundles._ignore_filter import _read_ignore_file
from prefect.cli.deploy._commands import init
from prefect.cli.deploy._config import _load_deploy_configs_and_actions
from prefect.cli.deploy._sla import _gather_deployment_sla_definitions
from prefect.cli.deploy._triggers import _gather_deployment_trigger_definitions
from prefect.deployments.base import (
    _deployment_already_saved_to_prefect_file,
    _save_deployment_to_prefect_file,
    create_default_prefect_yaml,
)
from prefect.filesystems import LocalFileSystem
from prefect.flows import _entrypoint_definition_and_source
from prefect.utilities.filesystem import create_default_ignore_file, tmpchdir

# Contains both Latin-1/CJK characters (which silently mojibake under cp1252)
# and U+1F3CF (UTF-8 bytes include 0x8f, which raises UnicodeDecodeError under cp1252).
UTF8_SAMPLE = "rapport-\u00e9t\u00e9-\u65e5\u672c-\U0001f3cf"


def test_load_deploy_configs_reads_utf8_prefect_yaml(tmp_path: Path):
    prefect_file = tmp_path / "prefect.yaml"
    prefect_file.write_text(
        f"name: {UTF8_SAMPLE}\n"
        "prefect-version: 3.0.0\n"
        "deployments:\n"
        f"  - name: {UTF8_SAMPLE}\n"
        "    entrypoint: flow.py:fn\n",
        encoding="utf-8",
    )

    configs, _ = _load_deploy_configs_and_actions(prefect_file, console=Console())
    assert len(configs) == 1
    assert configs[0]["name"] == UTF8_SAMPLE


def test_save_and_check_deployment_roundtrip_utf8(tmp_path: Path):
    prefect_file = tmp_path / "prefect.yaml"
    with tmpchdir(str(tmp_path)):
        assert create_default_prefect_yaml(
            str(tmp_path),
            name=UTF8_SAMPLE,
            contents={
                "deployments": [{"name": UTF8_SAMPLE, "entrypoint": "flow.py:fn"}]
            },
        )
        assert _deployment_already_saved_to_prefect_file(
            {"name": UTF8_SAMPLE, "entrypoint": "flow.py:fn"},
            prefect_file=prefect_file,
        )

        second_name = f"second-{UTF8_SAMPLE}"
        _save_deployment_to_prefect_file(
            {
                "name": second_name,
                "entrypoint": "flow.py:other",
                "parameter_openapi_schema": {},
            },
            prefect_file=prefect_file,
        )
        assert _deployment_already_saved_to_prefect_file(
            {"name": second_name, "entrypoint": "flow.py:other"},
            prefect_file=prefect_file,
        )


def test_gather_sla_and_trigger_definitions_read_utf8_files(tmp_path: Path):
    sla_yaml = tmp_path / "sla.yaml"
    sla_yaml.write_text(f"sla:\n  - name: {UTF8_SAMPLE}\n", encoding="utf-8")
    assert _gather_deployment_sla_definitions([str(sla_yaml)], None) == [
        {"name": UTF8_SAMPLE}
    ]

    sla_json = tmp_path / "sla.json"
    sla_json.write_text(
        json.dumps({"sla": [{"name": UTF8_SAMPLE}]}, ensure_ascii=False),
        encoding="utf-8",
    )
    assert _gather_deployment_sla_definitions([str(sla_json)], None) == [
        {"name": UTF8_SAMPLE}
    ]

    trg_yaml = tmp_path / "triggers.yaml"
    trg_yaml.write_text(f"triggers:\n  - name: {UTF8_SAMPLE}\n", encoding="utf-8")
    assert _gather_deployment_trigger_definitions([str(trg_yaml)], []) == [
        {"name": UTF8_SAMPLE}
    ]

    trg_json = tmp_path / "triggers.json"
    trg_json.write_text(
        json.dumps({"triggers": [{"name": UTF8_SAMPLE}]}, ensure_ascii=False),
        encoding="utf-8",
    )
    assert _gather_deployment_trigger_definitions([str(trg_json)], []) == [
        {"name": UTF8_SAMPLE}
    ]


def test_entrypoint_definition_and_source_reads_utf8(tmp_path: Path):
    flow_file = tmp_path / "utf8_flow.py"
    flow_file.write_text(
        f"# {UTF8_SAMPLE}\nfrom prefect import flow\n\n@flow\ndef my_flow():\n    return '{UTF8_SAMPLE}'\n",
        encoding="utf-8",
    )

    node, source_code, parts = _entrypoint_definition_and_source(f"{flow_file}:my_flow")
    assert node is not None and node.name == "my_flow"
    assert UTF8_SAMPLE in source_code
    assert parts == ["my_flow"]


def test_ignore_file_helpers_read_and_write_utf8(tmp_path: Path):
    assert create_default_ignore_file(str(tmp_path))

    ignore_file = tmp_path / ".prefectignore"
    ignore_file.write_text(f"# {UTF8_SAMPLE}\n*.ignored\n", encoding="utf-8")
    assert _read_ignore_file(ignore_file) == ["*.ignored"]

    src_dir = tmp_path / "src"
    dst_dir = tmp_path / "dst"
    src_dir.mkdir()
    (src_dir / "keep.txt").write_text("ok", encoding="utf-8")
    (src_dir / "skip.ignored").write_text("no", encoding="utf-8")

    fs = LocalFileSystem(basepath=str(dst_dir))
    fs.put_directory(
        local_path=str(src_dir),
        to_path=str(dst_dir),
        ignore_file=str(ignore_file),
    )
    assert (dst_dir / "keep.txt").exists()
    assert not (dst_dir / "skip.ignored").exists()


async def test_init_command_reads_recipes_with_utf8(tmp_path: Path):
    with tmpchdir(str(tmp_path)):
        with (
            patch("prefect.cli._app.is_interactive", return_value=True),
            patch(
                "prefect.cli._prompts.prompt_select_from_table",
                return_value={"name": "local"},
            ),
        ):
            await init(name=UTF8_SAMPLE)

        assert (tmp_path / "prefect.yaml").exists()


@pytest.mark.parametrize("recipe", ["local"])
def test_deploy_paths_specify_explicit_encoding_under_warn_default_encoding(
    tmp_path: Path, recipe: str
):
    script = f"""
import asyncio
import json
import pathlib
import warnings
from rich.console import Console

from prefect.bundles._ignore_filter import _read_ignore_file
from prefect.cli.deploy._commands import init
from prefect.cli.deploy._config import _load_deploy_configs_and_actions
from prefect.cli.deploy._sla import _gather_deployment_sla_definitions
from prefect.cli.deploy._triggers import _gather_deployment_trigger_definitions
from prefect.deployments.base import (
    _deployment_already_saved_to_prefect_file,
    _save_deployment_to_prefect_file,
    configure_project_by_recipe,
    create_default_prefect_yaml,
    initialize_project,
)
from prefect.filesystems import LocalFileSystem
from prefect.flows import _entrypoint_definition_and_source
from prefect.utilities.filesystem import create_default_ignore_file, tmpchdir

root = pathlib.Path({str(tmp_path)!r})
sample = {UTF8_SAMPLE!r}

with warnings.catch_warnings():
    warnings.simplefilter("error", EncodingWarning)

    proj = root / "proj"
    proj.mkdir()
    with tmpchdir(str(proj)):
        assert create_default_ignore_file(".")
        assert create_default_prefect_yaml(
            ".",
            name=sample,
            contents={{"deployments": [{{"name": sample, "entrypoint": "flow.py:fn"}}]}},
        )
        prefect_file = proj / "prefect.yaml"
        assert _deployment_already_saved_to_prefect_file(
            {{"name": sample, "entrypoint": "flow.py:fn"}},
            prefect_file=prefect_file,
        )
        _save_deployment_to_prefect_file(
            {{
                "name": f"two-{{sample}}",
                "entrypoint": "flow.py:fn2",
                "parameter_openapi_schema": {{}},
            }},
            prefect_file=prefect_file,
        )
        configs, _ = _load_deploy_configs_and_actions(prefect_file, console=Console())
        assert [c["name"] for c in configs] == [sample, f"two-{{sample}}"]

    init_proj = root / "init_proj"
    init_proj.mkdir()
    with tmpchdir(str(init_proj)):
        initialize_project(name=sample, recipe={recipe!r})

    cmd_proj = root / "cmd_proj"
    cmd_proj.mkdir()
    with tmpchdir(str(cmd_proj)):
        asyncio.run(init(name=sample, recipe={recipe!r}))

    configure_project_by_recipe({recipe!r}, name=sample)

    sla_yaml = root / "sla.yaml"
    sla_yaml.write_text(f"sla:\\n  - name: {{sample}}\\n", encoding="utf-8")
    sla_json = root / "sla.json"
    sla_json.write_text(json.dumps({{"sla": [{{"name": sample}}]}}, ensure_ascii=False), encoding="utf-8")
    assert _gather_deployment_sla_definitions([str(sla_yaml), str(sla_json)], None) == [
        {{"name": sample}},
        {{"name": sample}},
    ]

    trg_yaml = root / "triggers.yaml"
    trg_yaml.write_text(f"triggers:\\n  - name: {{sample}}\\n", encoding="utf-8")
    trg_json = root / "triggers.json"
    trg_json.write_text(json.dumps({{"triggers": [{{"name": sample}}]}}, ensure_ascii=False), encoding="utf-8")
    assert _gather_deployment_trigger_definitions([str(trg_yaml), str(trg_json)], []) == [
        {{"name": sample}},
        {{"name": sample}},
    ]

    flow_file = root / "flow.py"
    flow_file.write_text(
        f"# {{sample}}\\ndef fn():\\n    return 1\\n",
        encoding="utf-8",
    )
    node, src, _ = _entrypoint_definition_and_source(f"{{flow_file}}:fn")
    assert node.name == "fn" and sample in src

    ign = root / ".prefectignore"
    ign.write_text(f"# {{sample}}\\n*.tmp\\n", encoding="utf-8")
    assert _read_ignore_file(ign) == ["*.tmp"]

    src_dir = root / "src"
    dst_dir = root / "dst"
    src_dir.mkdir()
    (src_dir / "a.txt").write_text("hi", encoding="utf-8")
    fs = LocalFileSystem(basepath=str(dst_dir))
    fs.put_directory(local_path=str(src_dir), to_path=str(dst_dir), ignore_file=str(ign))
    assert (dst_dir / "a.txt").exists()
"""
    env = os.environ.copy()
    env["PYTHONUTF8"] = "0"
    env["PREFECT_HOME"] = str(tmp_path / ".prefect_home")
    result = subprocess.run(
        [sys.executable, "-X", "warn_default_encoding", "-c", script],
        capture_output=True,
        text=True,
        env=env,
        check=False,
    )
    assert result.returncode == 0, f"STDOUT:\n{result.stdout}\nSTDERR:\n{result.stderr}"
