from __future__ import annotations

import os
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

from prefect.flows import _entrypoint_definition_and_source

UTF8_NAME = "rapport-été-日本"
EMOJI_DESCRIPTION = "Nightly run \U0001f3c1"  # UTF-8 contains 0x8F and 0x81


def _run_utf8_subprocess(code: str, cwd: Path) -> subprocess.CompletedProcess[str]:
    env = os.environ.copy()
    # Force legacy locale encoding on Windows (cp1252) while keeping Python
    # EncodingWarning active on every platform.
    env["PYTHONUTF8"] = "0"
    env["PYTHONIOENCODING"] = "utf-8"
    return subprocess.run(
        [sys.executable, "-X", "warn_default_encoding", "-c", textwrap.dedent(code)],
        cwd=cwd,
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )


def test_deploy_paths_explicit_encoding(tmp_path: Path):
    """All deploy-path file reads and writes specify encoding (or use tokenize.open)."""
    script = f"""
    import asyncio
    import json
    import warnings
    from pathlib import Path
    from unittest.mock import patch

    from rich.console import Console

    import prefect
    from prefect.cli.deploy import _commands
    from prefect.cli.deploy._config import _load_deploy_configs_and_actions
    from prefect.cli.deploy._sla import _gather_deployment_sla_definitions
    from prefect.cli.deploy._triggers import _gather_deployment_trigger_definitions
    from prefect.deployments.base import (
        _deployment_already_saved_to_prefect_file,
        _save_deployment_to_prefect_file,
        configure_project_by_recipe,
        create_default_prefect_yaml,
    )
    from prefect.flows import _entrypoint_definition_and_source
    from prefect.utilities.filesystem import create_default_ignore_file

    root = Path({str(tmp_path)!r})
    prefect_root = str(Path(prefect.__file__).resolve().parent)

    prefect_yaml = root / "prefect.yaml"
    prefect_yaml.write_text(
        "deployments:\\n"
        f"- name: {UTF8_NAME}\\n"
        f"  description: {EMOJI_DESCRIPTION}\\n"
        "  entrypoint: flow.py:my_flow\\n",
        encoding="utf-8",
    )

    sla_yaml = root / "sla.yaml"
    sla_yaml.write_text(
        f"sla:\\n- name: {UTF8_NAME}\\n  description: {EMOJI_DESCRIPTION}\\n",
        encoding="utf-8",
    )
    sla_json = root / "sla.json"
    sla_json.write_text(
        json.dumps({{"sla": [{{"name": {UTF8_NAME!r}, "description": {EMOJI_DESCRIPTION!r}}}]}}),
        encoding="utf-8",
    )

    trigger_yaml = root / "trigger.yaml"
    trigger_yaml.write_text(
        f"triggers:\\n- name: {UTF8_NAME}\\n  description: {EMOJI_DESCRIPTION}\\n",
        encoding="utf-8",
    )
    trigger_json = root / "trigger.json"
    trigger_json.write_text(
        json.dumps({{"triggers": [{{"name": {UTF8_NAME!r}, "description": {EMOJI_DESCRIPTION!r}}}]}}),
        encoding="utf-8",
    )

    flow_file = root / "utf8_flow.py"
    flow_file.write_text(
        f'def my_flow():\\n    \"\"\"{UTF8_NAME} {EMOJI_DESCRIPTION}\"\"\"\\n',
        encoding="utf-8",
    )

    default_dir = root / "new_project"
    default_dir.mkdir()

    # Fake recipe directory under a patched __module_path__ to exercise
    # _commands.init() lines that read recipe prefect.yaml files.
    fake_module = root / "fake_prefect"
    recipe_dir = fake_module / "deployments" / "recipes" / "demo"
    recipe_dir.mkdir(parents=True)
    (recipe_dir / "prefect.yaml").write_text(
        f"description: {UTF8_NAME} {EMOJI_DESCRIPTION}\\n"
        f"required_inputs:\\n  greeting: {EMOJI_DESCRIPTION}\\n",
        encoding="utf-8",
    )

    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always", EncodingWarning)

        configs, _ = _load_deploy_configs_and_actions(prefect_yaml, console=Console())
        assert configs[0]["name"] == {UTF8_NAME!r}
        assert configs[0]["description"] == {EMOJI_DESCRIPTION!r}

        assert _gather_deployment_sla_definitions([str(sla_yaml)], None) == [
            {{"name": {UTF8_NAME!r}, "description": {EMOJI_DESCRIPTION!r}}}
        ]
        assert _gather_deployment_sla_definitions([str(sla_json)], None) == [
            {{"name": {UTF8_NAME!r}, "description": {EMOJI_DESCRIPTION!r}}}
        ]

        assert _gather_deployment_trigger_definitions([str(trigger_yaml)], []) == [
            {{"name": {UTF8_NAME!r}, "description": {EMOJI_DESCRIPTION!r}}}
        ]
        assert _gather_deployment_trigger_definitions([str(trigger_json)], []) == [
            {{"name": {UTF8_NAME!r}, "description": {EMOJI_DESCRIPTION!r}}}
        ]

        assert create_default_prefect_yaml(str(default_dir), name={UTF8_NAME!r}) is True
        assert create_default_ignore_file(str(default_dir)) is True
        assert configure_project_by_recipe("local") is not None
        assert _deployment_already_saved_to_prefect_file(
            {{"name": {UTF8_NAME!r}, "entrypoint": "flow.py:my_flow"}},
            prefect_file=prefect_yaml,
        )
        _save_deployment_to_prefect_file(
            {{
                "name": {UTF8_NAME!r},
                "description": {EMOJI_DESCRIPTION!r},
                "entrypoint": "flow.py:my_flow",
                "parameter_openapi_schema": {{}},
            }},
            prefect_file=prefect_yaml,
        )

        # Reload after saving to verify the write side preserved UTF-8
        reloaded, _ = _load_deploy_configs_and_actions(prefect_yaml, console=Console())
        assert reloaded[0]["name"] == {UTF8_NAME!r}
        assert reloaded[0]["description"] == {EMOJI_DESCRIPTION!r}

        # Flow entrypoint reads (both path:func and module.func forms)
        _, src_path, _ = _entrypoint_definition_and_source(f"{{flow_file}}:my_flow")
        assert {UTF8_NAME!r} in src_path
        assert {EMOJI_DESCRIPTION!r} in src_path

        import sys as _sys
        _sys.path.insert(0, str(root))
        _, src_mod, _ = _entrypoint_definition_and_source("utf8_flow.my_flow")
        assert {UTF8_NAME!r} in src_mod
        assert {EMOJI_DESCRIPTION!r} in src_mod

        # Exercise both recipe reads in _commands.init()
        with (
            patch.object(prefect, "__module_path__", fake_module),
            patch.object(_commands._cli, "is_interactive", return_value=True),
            patch("prefect.cli._prompts.prompt_select_from_table", return_value={{"name": "demo"}}),
            patch("prefect.deployments.initialize_project", return_value=[]),
        ):
            asyncio.run(_commands.init(fields=[{f"greeting={UTF8_NAME}"!r}]))

    prefect_encoding_warnings = [
        f"{{w.filename}}:{{w.lineno}}: {{w.message}}"
        for w in caught
        if issubclass(w.category, EncodingWarning)
        and Path(w.filename).resolve().is_relative_to(Path(prefect_root))
    ]
    assert not prefect_encoding_warnings, "\\n".join(prefect_encoding_warnings)
    """
    result = _run_utf8_subprocess(script, cwd=tmp_path)
    assert result.returncode == 0, f"STDOUT:\n{result.stdout}\nSTDERR:\n{result.stderr}"


@pytest.mark.parametrize("form", ["path", "module"])
def test_entrypoint_source_honors_pep263_encoding_cookie(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, form: str
):
    """_entrypoint_definition_and_source honors PEP 263 declarations (e.g. latin-1)."""
    flow_file = tmp_path / "latin1_mod_for_15869.py"
    flow_file.write_bytes(
        b'# -*- coding: latin-1 -*-\ndef my_flow():\n    """latin1-\xe9"""\n'
    )
    if form == "path":
        entrypoint = f"{flow_file}:my_flow"
    else:
        monkeypatch.syspath_prepend(str(tmp_path))
        entrypoint = "latin1_mod_for_15869.my_flow"

    _, source_code, parts = _entrypoint_definition_and_source(entrypoint)
    assert parts == ["my_flow"]
    assert "latin1-é" in source_code


def test_entrypoint_source_reads_utf8_without_locale_dependency(tmp_path: Path):
    """UTF-8 flow source with non-cp1252 bytes loads cleanly under PYTHONUTF8=0."""
    flow_file = tmp_path / "utf8_non_cp1252.py"
    flow_file.write_text(
        f'def my_flow():\n    """{UTF8_NAME} {EMOJI_DESCRIPTION}"""\n',
        encoding="utf-8",
    )
    script = f"""
    from prefect.flows import _entrypoint_definition_and_source

    _, source_code, _ = _entrypoint_definition_and_source({f"{flow_file}:my_flow"!r})
    assert {UTF8_NAME!r} in source_code
    assert {EMOJI_DESCRIPTION!r} in source_code
    """
    result = _run_utf8_subprocess(script, cwd=tmp_path)
    assert result.returncode == 0, f"STDOUT:\n{result.stdout}\nSTDERR:\n{result.stderr}"


def test_save_and_reload_prefect_yaml_utf8_under_legacy_locale(tmp_path: Path):
    """Saving and loading prefect.yaml preserves non-cp1252 UTF-8 under PYTHONUTF8=0."""
    prefect_yaml = tmp_path / "prefect.yaml"
    prefect_yaml.write_text(
        "deployments:\n"
        f"- name: {UTF8_NAME}\n"
        f"  description: {EMOJI_DESCRIPTION}\n"
        "  entrypoint: flow.py:my_flow\n",
        encoding="utf-8",
    )
    script = f"""
    from pathlib import Path
    from rich.console import Console
    from prefect.cli.deploy._config import _load_deploy_configs_and_actions
    from prefect.deployments.base import _save_deployment_to_prefect_file

    prefect_yaml = Path({str(prefect_yaml)!r})
    _save_deployment_to_prefect_file(
        {{
            "name": {UTF8_NAME!r},
            "description": {EMOJI_DESCRIPTION!r},
            "entrypoint": "flow.py:my_flow",
            "parameter_openapi_schema": {{}},
        }},
        prefect_file=prefect_yaml,
    )
    configs, _ = _load_deploy_configs_and_actions(prefect_yaml, console=Console())
    assert configs[0]["name"] == {UTF8_NAME!r}, f"got {{configs[0]['name']!a}}"
    assert configs[0]["description"] == {EMOJI_DESCRIPTION!r}, f"got {{configs[0]['description']!a}}"
    """
    result = _run_utf8_subprocess(script, cwd=tmp_path)
    assert result.returncode == 0, f"STDOUT:\n{result.stdout}\nSTDERR:\n{result.stderr}"
