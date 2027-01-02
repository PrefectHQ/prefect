import asyncio
import datetime
import inspect
import io
import logging
import os
import re
import shutil
import subprocess
import sys
import time
import uuid
import warnings
from copy import deepcopy
from pathlib import Path
from textwrap import dedent
from typing import Any, Optional
from unittest.mock import ANY, AsyncMock, MagicMock, Mock, call

import pytest
import uv

from prefect import flow
from prefect._internal.compatibility.deprecated import PrefectDeprecationWarning
from prefect.blocks.core import Block
from prefect.blocks.system import Secret
from prefect.client.orchestration import PrefectClient, get_client
from prefect.client.schemas.filters import LogFilter, LogFilterFlowRunId
from prefect.deployments.steps import run_step
from prefect.deployments.steps.core import (
    _STEP_LOGGER,
    StepExecutionError,
    _observe_step_completion,
    _UncheckedStepError,
    _use_step_logger,
    _validate_step,
    _validate_steps,
    run_steps,
)
from prefect.deployments.steps.pull import agit_clone, set_working_directory
from prefect.deployments.steps.utility import _read_stream, run_shell_script
from prefect.logging.handlers import APILogHandler
from prefect.logging.loggers import flow_run_logger
from prefect.settings import PREFECT_API_URL, temporary_settings
from prefect.utilities.filesystem import tmpchdir


@pytest.fixture
async def variables(prefect_client: PrefectClient):
    var1_name = f"test_variable_1_{uuid.uuid4()}"
    var2_name = f"test_variable_2_{uuid.uuid4()}"
    await prefect_client._client.post(
        "/variables/", json={"name": var1_name, "value": "test_value_1"}
    )
    await prefect_client._client.post(
        "/variables/", json={"name": var2_name, "value": "test_value_2"}
    )
    return var1_name, var2_name


@pytest.fixture(scope="session")
def set_dummy_env_var():
    import os

    os.environ["DUMMY_ENV_VAR"] = "dummy"


class TestRunStep:
    async def test_run_step_runs_importable_functions(self):
        output = await run_step(
            {
                "prefect.deployments.steps.run_shell_script": {
                    "script": "echo 'this is a test'",
                }
            },
        )
        assert isinstance(output, dict)
        assert output == {
            "stdout": "this is a test",
            "stderr": "",
        }

    async def test_run_step_errors_with_improper_format(self):
        with pytest.raises(ValueError, match="unexpected"):
            await run_step(
                {
                    "prefect.deployments.steps.run_shell_script": {
                        "script": "echo 'this is a test'"
                    },
                    "jedi": 0,
                }
            )

    async def test_run_step_resolves_block_document_references_before_running(self):
        secret_name = f"test-secret-{uuid.uuid4()}"
        await Secret(value="echo 'I am a secret!'").save(name=secret_name)

        output = await run_step(
            {
                "prefect.deployments.steps.run_shell_script": {
                    "script": f"{{{{ prefect.blocks.secret.{secret_name} }}}}",
                }
            }
        )
        assert isinstance(output, dict)
        assert output == {
            "stdout": "I am a secret!",
            "stderr": "",
        }

    async def test_run_step_resolves_environment_variables_before_running(
        self, monkeypatch
    ):
        monkeypatch.setenv("TEST_ENV_VAR", "test_value")
        output = await run_step(
            {
                "prefect.deployments.steps.run_shell_script": {
                    "script": 'echo "{{ $TEST_ENV_VAR }}"',
                }
            }
        )
        assert isinstance(output, dict)
        assert output == {
            "stdout": "test_value",
            "stderr": "",
        }

    async def test_run_step_resolves_variables_before_running(self, variables):
        var1_name, var2_name = variables
        output = await run_step(
            {
                "prefect.deployments.steps.run_shell_script": {
                    "script": (
                        f"echo '{{{{ prefect.variables.{var1_name} }}}}:{{{{"
                        f" prefect.variables.{var2_name} }}}}'"
                    ),
                }
            }
        )
        assert isinstance(output, dict)
        assert output == {
            "stdout": "test_value_1:test_value_2",
            "stderr": "",
        }

    async def test_run_step_runs_async_functions(self):
        output = await run_step(
            {
                "anyio.run_process": {
                    "command": ["echo", "hello world"],
                }
            }
        )
        assert output.returncode == 0
        assert output.stdout.decode().strip() == "hello world"

    async def test_requirement_installation_successful(self, monkeypatch):
        """
        Test that the function attempts to install the package and succeeds.
        """
        monkeypatch.setattr("prefect.__version__", "3.6.0")

        import_module_mock = MagicMock()
        monkeypatch.setattr(
            "prefect.deployments.steps.core.import_module", import_module_mock
        )

        monkeypatch.setattr(subprocess, "check_call", MagicMock())

        import_object_mock = MagicMock(side_effect=[ImportError, lambda x: x])
        monkeypatch.setattr(
            "prefect.deployments.steps.core.import_object", import_object_mock
        )

        await run_step(
            {"test_module.test_function": {"requires": "test-package>=1.0.0", "x": 1}}
        )

        import_module_mock.assert_called_once_with("test_package")
        assert (
            import_object_mock.call_count == 2
        )  # once before and once after installation
        subprocess.check_call.assert_called_once_with(
            [
                uv.find_uv_bin(),
                "pip",
                "install",
                "prefect==3.6.0",
                "test-package>=1.0.0",
            ],
            stdout=sys.stdout,
            stderr=sys.stderr,
        )

    @pytest.mark.parametrize(
        "package,expected",
        [
            ("prefect-aws", "prefect[aws]"),
            ("prefect-gcp", "prefect[gcp]"),
            ("prefect-azure", "prefect[azure]"),
            ("prefect-docker", "prefect[docker]"),
            ("prefect-kubernetes", "prefect[kubernetes]"),
        ],
    )
    async def test_requirement_installation_uses_prefect_extras(
        self, monkeypatch, package, expected
    ):
        monkeypatch.setattr("prefect.__version__", "3.6.0")

        import_module_mock = MagicMock()
        monkeypatch.setattr(
            "prefect.deployments.steps.core.import_module", import_module_mock
        )

        monkeypatch.setattr(subprocess, "check_call", MagicMock())

        import_object_mock = MagicMock(side_effect=[ImportError, lambda x: x])
        monkeypatch.setattr(
            "prefect.deployments.steps.core.import_object", import_object_mock
        )

        await run_step({"test_module.test_function": {"requires": package, "x": 1}})

        import_module_mock.assert_called_once_with(package.replace("-", "_"))
        assert (
            import_object_mock.call_count == 2
        )  # once before and once after installation
        subprocess.check_call.assert_called_once_with(
            [uv.find_uv_bin(), "pip", "install", "prefect==3.6.0", expected],
            stdout=sys.stdout,
            stderr=sys.stderr,
        )

    async def test_install_multiple_requirements(self, monkeypatch):
        """
        Test that passing multiple requirements installs all of them.
        """
        monkeypatch.setattr("prefect.__version__", "3.6.0")

        import_module_mock = MagicMock(side_effect=[None, ImportError])
        monkeypatch.setattr(
            "prefect.deployments.steps.core.import_module", import_module_mock
        )

        monkeypatch.setattr(subprocess, "check_call", MagicMock())

        import_object_mock = MagicMock(side_effect=[lambda x: x])
        monkeypatch.setattr(
            "prefect.deployments.steps.core.import_object", import_object_mock
        )

        await run_step(
            {
                "test_module.test_function": {
                    "requires": ["test-package>=1.0.0", "another"],
                    "x": 1,
                }
            }
        )

        import_module_mock.assert_has_calls([call("test_package"), call("another")])
        subprocess.check_call.assert_called_once_with(
            [
                uv.find_uv_bin(),
                "pip",
                "install",
                "prefect==3.6.0",
                "test-package>=1.0.0",
                "another",
            ],
            stdout=sys.stdout,
            stderr=sys.stderr,
        )

    async def test_requirement_installation_failure(self, monkeypatch, caplog):
        """
        Test that the function logs a warning if it fails to install the package.
        """
        # Mocking the import_module function to always raise ImportError
        monkeypatch.setattr(
            "prefect.deployments.steps.core.import_module",
            MagicMock(side_effect=ImportError),
        )

        # Mock subprocess.check_call to simulate failed package installation
        monkeypatch.setattr(
            subprocess,
            "check_call",
            MagicMock(side_effect=subprocess.CalledProcessError(1, ["pip"])),
        )

        with pytest.raises(ImportError):
            await run_step(
                {
                    "test_module.test_function": {
                        "requires": "nonexistent-package>=1.0.0"
                    }
                }
            )

        assert subprocess.check_call.called
        record = next(
            (
                record
                for record in caplog.records
                if "Unable to install required packages" in record.message
            ),
            None,
        )
        assert record is not None, "No warning was logged"
        assert record.levelname == "WARNING"


class TestValidateStep:
    @pytest.fixture(autouse=True)
    def custom_steps(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> str:
        """Creates a module with steps that fail if they are called"""
        module_name = f"custom_steps_{uuid.uuid4().hex}"
        (tmp_path / f"{module_name}.py").write_text(
            dedent(
                """
                import functools

                def step(a, *, b=None):
                    raise AssertionError("steps must not run during validation")

                async def async_step(a):
                    raise AssertionError("steps must not run during validation")

                @functools.wraps(step)
                def wrapped_step(*args, **kwargs):
                    raise AssertionError("steps must not run during validation")

                def step_with_kwargs(**kwargs):
                    raise AssertionError("steps must not run during validation")
                """
            )
        )
        monkeypatch.chdir(tmp_path)
        monkeypatch.setattr(
            "prefect.deployments.steps.core.install_packages",
            Mock(side_effect=AssertionError("packages must not be installed")),
        )
        yield module_name
        sys.modules.pop(module_name, None)

    @pytest.mark.parametrize(
        "step",
        [
            {
                "prefect.deployments.steps.git_clone": {
                    "id": "clone",
                    "requires": "not-an-installed-package",
                    "repository": "{{ $REPOSITORY }}",
                    "branch": "{{ prefect.variables.branch }}",
                    "credentials": "{{ prefect.blocks.github-credentials.missing }}",
                }
            },
            {
                "prefect.deployments.steps.set_working_directory": {
                    "directory": "{{ clone.directory }}/app"
                }
            },
            # Resolved to a mapping after the build steps have run
            {"prefect.deployments.steps.set_working_directory": "{{ build.inputs }}"},
            {"prefect.deployments.steps.pull_from_remote_storage": {"any": "setting"}},
            {"CUSTOM.step": {"a": 1, "b": 2}},
            {"CUSTOM:step": {"a": 1}},
            {"CUSTOM.py:step": {"a": 1}},
            {"CUSTOM.async_step": {"a": 1}},
            {"CUSTOM.wrapped_step": {"a": 1}},
            # Accepted by the `async_dispatch` decorator
            {"prefect.deployments.steps.git_clone": {"repository": ".", "_sync": True}},
            {"CUSTOM.step_with_kwargs": {"anything": 1}},
            # Does not have a signature
            {"builtins.dict": {"a": 1}},
        ],
    )
    def test_valid_step(self, step: dict[str, Any], custom_steps: str):
        step = {name.replace("CUSTOM", custom_steps): step[name] for name in step}
        original = deepcopy(step)

        _validate_step(step)

        assert step == original

    @pytest.mark.parametrize(
        "step, error",
        [
            ({"set_working_directory": {"directory": "."}}, "not a full import path"),
            ({"CUSTOM..step": {"a": 1}}, "not a full import path"),
            ({".step": {"a": 1}}, "not a full import path"),
            ({"CUSTOM.py:": {"a": 1}}, "not a full import path"),
            (
                {"prefect.deployment.steps.set_working_directory": {"directory": "."}},
                "does not exist in the installed version of Prefect",
            ),
            (
                {"prefect.deployments.steps.not_a_step": {}},
                "does not exist in the installed version of Prefect",
            ),
            (
                {"prefect.deployments.steps": {}},
                "does not exist in the installed version of Prefect",
            ),
            (
                {
                    "prefect.deployments.steps.git_clone": None,
                    "repository": "https://github.com/org/repo.git",
                },
                "unexpected additional keys: repository",
            ),
            (
                {"prefect.deployments.steps.set_working_directory": None},
                "must be a mapping",
            ),
            (
                {"prefect.deployments.steps.set_working_directory": "/app"},
                "must be a mapping",
            ),
            (
                {
                    "prefect.deployments.steps.git_clone": {
                        "repository": "https://github.com/org/repo.git",
                        "set_working_directory": "{{ clone.directory }}/app",
                    }
                },
                "does not accept 'set_working_directory'. Accepted inputs: repository,",
            ),
            ({"CUSTOM.step": {"a": 1, "c": 2}}, "does not accept 'c'"),
            ({"CUSTOM.py:step": {"c": 2}}, "does not accept 'c'"),
            ({"CUSTOM.async_step": {"c": 2}}, "does not accept 'c'"),
            (
                {
                    "prefect.deployments.steps.set_working_directory": {
                        "directory": ".",
                        "_sync": True,
                    }
                },
                "does not accept '_sync'",
            ),
            # Invalid wherever the package is installed
            ({"not_installed.steps.step": None}, "must be a mapping"),
        ],
    )
    def test_invalid_step(self, step: dict[str, Any], error: str, custom_steps: str):
        step = {name.replace("CUSTOM", custom_steps): step[name] for name in step}

        with pytest.raises(ValueError, match=re.escape(error)):
            _validate_step(step)

    @pytest.mark.parametrize(
        "name, reason",
        [
            ("not_installed.steps.step", "No module named 'not_installed'"),
            ("CUSTOM.not_a_step", "has no attribute 'not_a_step'"),
            ("/not/here/steps.py:step", "the script does not exist here"),
        ],
    )
    def test_step_that_cannot_be_loaded(
        self, name: str, reason: str, custom_steps: str
    ):
        name = name.replace("CUSTOM", custom_steps)

        with pytest.raises(_UncheckedStepError, match=re.escape(reason)):
            _validate_step({name: {"requires": "not-installed", "a": 1}})

    def test_inputs_of_a_custom_decorator(self, custom_steps: str):
        # The decorator may accept it, even though the wrapped function does not
        with pytest.raises(_UncheckedStepError, match="does not accept 'retries'"):
            _validate_step({f"{custom_steps}.wrapped_step": {"a": 1, "retries": 3}})

    def test_inputs_of_a_step_with_a_version_that_may_change(self, custom_steps: str):
        with pytest.raises(_UncheckedStepError, match="does not accept 'c'") as exc:
            _validate_step({f"{custom_steps}.step": {"c": 1}}, version_may_change=True)
        assert exc.value.loaded

        with pytest.raises(ValueError, match="does not accept 'c'"):
            _validate_step(
                {"prefect.deployments.steps.git_clone": {"c": 1}},
                version_may_change=True,
            )
        with pytest.raises(ValueError, match="must be a mapping"):
            _validate_step({f"{custom_steps}.step": None}, version_may_change=True)


class TestValidateSteps:
    @pytest.fixture(autouse=True)
    def project(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
        monkeypatch.chdir(tmp_path)
        return tmp_path

    def test_returns_result_for_each_step(self, project: Path):
        (project / "my_steps.py").write_text("def step(a): ...")
        (project / "broken.py").write_text("settings = {}\nsettings['missing']")

        set_working_directory = "prefect.deployments.steps.set_working_directory"
        results = _validate_steps(
            [
                ({"my_steps.step": {"b": 1}}, False),
                ({set_working_directory: {"path": "."}}, True),
                ({"my_steps.step": {"a": datetime.date(2025, 1, 1)}}, True),
                ({"broken.py:step": {}}, True),
                ({set_working_directory: {"directory": "."}}, True),
                ({"my_steps.step": {"b": 1}}, True),
            ]
        )

        assert [type(result) for result in results] == [
            ValueError,
            ValueError,
            type(None),
            _UncheckedStepError,
            type(None),
            _UncheckedStepError,
        ]
        assert "'my_steps.step' does not accept 'b'" in str(results[0])
        assert "does not accept 'path'" in str(results[1])
        assert "settings['missing']" in results[3].script_traceback
        assert not results[3].loaded
        assert "'my_steps.step' does not accept 'b'" in str(results[5])
        assert results[5].loaded

    @pytest.mark.parametrize("name", ["prefect_utils.step", "prefect.py:step"])
    def test_custom_step_with_a_name_like_prefect(self, project: Path, name: str):
        (project / f"{name.split('.')[0]}.py").write_text(
            dedent(
                """
                import functools

                def original(a): ...

                @functools.wraps(original)
                def step(*args, **kwargs): ...
                """
            )
        )

        (result,) = _validate_steps([({name: {"a": 1, "retries": 3}}, False)])

        assert isinstance(result, _UncheckedStepError)
        assert "Ignore this if they are handled by a decorator" in str(result)

    def test_module_with_the_same_name_is_already_imported(
        self, project: Path, monkeypatch: pytest.MonkeyPatch
    ):
        (project / "my_steps.py").write_text("def step(a): ...")
        monkeypatch.setitem(sys.modules, "my_steps", Mock())

        (result,) = _validate_steps([({"my_steps.step": {"b": 1}}, False)])

        assert isinstance(result, _UncheckedStepError)
        assert "Ignore this if a different version" in str(result)

    @pytest.mark.parametrize(
        "name",
        ["{module}.step", "{module}:step", "{module}.py:step", "prefect.py:step"],
    )
    async def test_does_not_change_which_module_is_run(self, project: Path, name: str):
        module = (
            "prefect" if name.startswith("prefect") else f"steps_{uuid.uuid4().hex}"
        )
        helper = f"helper_{uuid.uuid4().hex}"
        app = project / "app"
        app.mkdir()
        for directory in (project, app):
            (directory / f"{helper}.py").write_text(f"DIRECTORY = {directory.name!r}")
            (directory / f"{module}.py").write_text(
                f"from {helper} import DIRECTORY\n"
                "def step(): return {'directory': DIRECTORY}"
            )
        steps = [
            {
                "prefect.deployments.steps.set_working_directory": {
                    "directory": str(app)
                }
            },
            {name.format(module=module): {"id": "custom"}},
        ]

        assert _validate_steps([(step, True) for step in steps]) == [None, None]
        assert helper not in sys.modules

        outputs = await run_steps(steps)
        assert outputs["custom"] == {"directory": "app"}

    def test_files_in_project_do_not_replace_dependencies(
        self, project: Path, monkeypatch: pytest.MonkeyPatch
    ):
        # Loading a flow from a script adds its directory to `sys.path`
        monkeypatch.syspath_prepend(project)
        (project / "my_steps.py").write_text("def step(a): ...")
        for name in ("json", "pydantic", "prefect"):
            (project / f"{name}.py").write_text("raise RuntimeError('wrong module')")

        (result,) = _validate_steps([({"my_steps.step": {"b": 1}}, False)])

        assert "does not accept 'b'" in str(result)

    @pytest.mark.parametrize("code", ["sys.exit(1)", "os._exit(1)", "input()"])
    def test_module_that_stops_the_process(self, project: Path, code: str):
        (project / "my_steps.py").write_text(f"import os, sys\n{code}")

        (result,) = _validate_steps([({"my_steps.step": {}}, False)])

        assert isinstance(result, _UncheckedStepError)
        assert "'my_steps.step' could not be" in str(result)

    def test_module_that_takes_too_long(
        self, project: Path, monkeypatch: pytest.MonkeyPatch
    ):
        monkeypatch.setattr(
            "prefect.deployments.steps.core._VALIDATION_TIMEOUT_SECONDS", 0.1
        )
        (project / "my_steps.py").write_text("import time\ntime.sleep(60)")

        (result,) = _validate_steps([({"my_steps.step": {}}, False)])

        assert isinstance(result, _UncheckedStepError)
        assert "took too long" in str(result)

    def test_module_that_stops_the_process_does_not_affect_other_steps(
        self, project: Path
    ):
        (project / "my_steps.py").write_text("import os\nos._exit(1)")

        results = _validate_steps(
            [
                ({"set_working_directory": {"directory": "."}}, False),
                ({"my_steps.step": {}}, True),
            ]
        )

        assert [type(result) for result in results] == [ValueError, _UncheckedStepError]

    def test_modules_of_steps_do_not_affect_each_other(self, project: Path):
        steps = []
        for directory in ("build", "pull"):
            (project / directory).mkdir()
            (project / directory / "helper.py").write_text(
                f"def transfer({directory}): ..."
            )
            (project / directory / "steps.py").write_text("from helper import transfer")
            steps.append(({f"{directory}/steps.py:transfer": {directory: 1}}, False))

        assert _validate_steps(steps) == [None, None]

    def test_does_not_wait_for_threads_of_a_module(
        self, project: Path, monkeypatch: pytest.MonkeyPatch
    ):
        # The process would be stopped and the step would not be checked
        monkeypatch.setattr(
            "prefect.deployments.steps.core._VALIDATION_TIMEOUT_SECONDS", 30
        )
        (project / "my_steps.py").write_text(
            "import threading, time\n"
            "threading.Thread(target=time.sleep, args=(60,)).start()\n"
            "def step(a): ..."
        )

        assert _validate_steps([({"my_steps.step": {"a": 1}}, False)]) == [None]

    def test_does_not_write_bytecode(
        self, project: Path, monkeypatch: pytest.MonkeyPatch
    ):
        monkeypatch.delenv("PYTHONDONTWRITEBYTECODE", raising=False)
        (project / "my_steps.py").write_text("def step(a): ...")

        assert _validate_steps([({"my_steps.step": {"a": 1}}, False)]) == [None]
        assert not (project / "__pycache__").exists()

    def test_uses_current_settings(self, project: Path):
        (project / "my_steps.py").write_text(
            "from prefect.settings import PREFECT_API_URL\n"
            "if PREFECT_API_URL.value() == 'http://test/api':\n"
            "    def step(a): ...\n"
        )

        with temporary_settings({PREFECT_API_URL: "http://test/api"}):
            assert _validate_steps([({"my_steps.step": {"a": 1}}, False)]) == [None]

    def test_does_not_start_a_process_for_prefect_steps(
        self, monkeypatch: pytest.MonkeyPatch
    ):
        monkeypatch.setattr(
            "prefect.deployments.steps.core.subprocess.run",
            Mock(side_effect=AssertionError("a process must not be started")),
        )

        assert _validate_steps([]) == []
        assert _validate_steps(
            [
                (
                    {
                        "prefect.deployments.steps.set_working_directory": {
                            "directory": "."
                        }
                    },
                    False,
                )
            ]
        ) == [None]


class TestRunSteps:
    def test_run_steps_does_not_expose_step_observer_argument(self):
        parameters = inspect.signature(run_steps).parameters

        assert "step_completion_callback" not in parameters
        assert "step_completion_observer" not in parameters

    @pytest.mark.usefixtures("clean_asserting_events_client")
    async def test_run_steps_emits_pull_step_events(
        self, monkeypatch: pytest.MonkeyPatch
    ):
        from prefect.events.clients import AssertingEventsClient

        flow_run_id = str(uuid.uuid4())
        monkeypatch.setenv("PREFECT__FLOW_RUN_ID", flow_run_id)
        # Monkeypatch the client class so all instances are AssertingEventsClient
        monkeypatch.setattr(
            "prefect.events.clients.PrefectEventsClient",
            AssertingEventsClient,
        )

        def fake_step(*, script: str, **kwargs: Any) -> dict[str, Any]:
            return {"result": script, **kwargs}

        monkeypatch.setattr(
            "prefect.deployments.steps.run_shell_script",
            fake_step,
        )

        steps = [
            {
                "prefect.deployments.steps.run_shell_script": {
                    "script": "first",
                    "id": "step-one",
                    "requires": "prefect>=3.0.0",
                    "extra": "value",
                }
            },
            {
                "prefect.deployments.steps.run_shell_script": {
                    "script": "second",
                }
            },
        ]

        output = await run_steps(steps, {})

        assert output["result"] == "second"
        # Should emit one event per step
        assert AssertingEventsClient.last
        events = [
            e
            for client in AssertingEventsClient.all
            if hasattr(client, "events")
            for e in client.events
            if f"prefect.flow-run.{flow_run_id}" in str(e.resource)
        ]
        assert len(events) == 2

        # Check first step event
        first_event = events[0]
        assert first_event.event == "prefect.flow-run.pull-step.executed"
        assert dict(first_event.resource) == {
            "prefect.resource.id": f"prefect.flow-run.{flow_run_id}",
        }
        first_payload = first_event.payload
        assert first_payload["index"] == 0
        assert first_payload["step_name"] == "run_shell_script"
        assert first_payload["duration_seconds"] >= 0
        assert first_payload["id"] == "step-one"
        # inputs includes reserved keywords like 'requires' and 'id'
        assert first_payload["inputs"] == {
            "script": "first",
            "id": "step-one",
            "requires": "prefect>=3.0.0",
            "extra": "value",
        }

        # Check second step event
        second_event = events[1]
        assert second_event.event == "prefect.flow-run.pull-step.executed"
        second_payload = second_event.payload
        assert second_payload["index"] == 1
        assert second_payload["step_name"] == "run_shell_script"

    async def test_run_steps_skips_event_without_flow_run_id(
        self, monkeypatch: pytest.MonkeyPatch
    ):
        from prefect.events.clients import AssertingEventsClient

        monkeypatch.delenv("PREFECT__FLOW_RUN_ID", raising=False)

        mock_events_client = AssertingEventsClient()
        get_events_client_called = False

        def mock_get_events_client(**kwargs):
            nonlocal get_events_client_called
            get_events_client_called = True
            return mock_events_client

        monkeypatch.setattr(
            "prefect.deployments.steps.core.get_events_client",
            mock_get_events_client,
            raising=False,
        )

        def fake_step(*, script: str, **kwargs: Any) -> dict[str, Any]:
            return {"result": script}

        monkeypatch.setattr(
            "prefect.deployments.steps.run_shell_script",
            fake_step,
        )

        steps = [
            {
                "prefect.deployments.steps.run_shell_script": {
                    "script": "first",
                }
            }
        ]

        await run_steps(steps, {})
        # get_events_client should not be called since there's no flow_run_id
        assert not get_events_client_called

    @pytest.mark.usefixtures("clean_asserting_events_client")
    async def test_run_steps_emits_event_on_failure(
        self, monkeypatch: pytest.MonkeyPatch
    ):
        from prefect.events.clients import AssertingEventsClient

        flow_run_id = str(uuid.uuid4())
        monkeypatch.setenv("PREFECT__FLOW_RUN_ID", flow_run_id)
        monkeypatch.setattr(
            "prefect.events.clients.PrefectEventsClient",
            AssertingEventsClient,
        )

        def fake_step(*, script: str, **kwargs: Any) -> dict[str, Any]:
            if script == "boom":
                raise RuntimeError("explode")
            return {"result": script}

        monkeypatch.setattr(
            "prefect.deployments.steps.run_shell_script",
            fake_step,
        )

        steps = [
            {
                "prefect.deployments.steps.run_shell_script": {
                    "script": "ok",
                    "id": "step-one",
                }
            },
            {
                "prefect.deployments.steps.run_shell_script": {
                    "script": "boom",
                    "id": "step-two",
                }
            },
        ]

        with pytest.raises(StepExecutionError):
            await run_steps(steps, {})

        # Should emit 2 events: 1 success for first step, 1 failure for second step
        assert AssertingEventsClient.last
        events = [
            e
            for client in AssertingEventsClient.all
            if hasattr(client, "events")
            for e in client.events
            if f"prefect.flow-run.{flow_run_id}" in str(e.resource)
        ]
        assert len(events) == 2

        # First event should be success
        first_event = events[0]
        assert first_event.event == "prefect.flow-run.pull-step.executed"
        first_payload = first_event.payload
        assert first_payload["id"] == "step-one"
        assert first_payload["index"] == 0

        # Second event should be failure
        second_event = events[1]
        assert second_event.event == "prefect.flow-run.pull-step.failed"
        second_payload = second_event.payload
        assert second_payload["id"] == "step-two"
        assert second_payload["index"] == 1
        assert second_payload["step_name"] == "run_shell_script"
        assert second_payload["inputs"]["script"] == "boom"

    @pytest.mark.usefixtures("clean_asserting_events_client")
    async def test_run_steps_does_not_expose_secrets_in_event(
        self, monkeypatch: pytest.MonkeyPatch
    ):
        from prefect.events.clients import AssertingEventsClient

        flow_run_id = str(uuid.uuid4())
        monkeypatch.setenv("PREFECT__FLOW_RUN_ID", flow_run_id)
        monkeypatch.setenv("SECRET_ENV_VAR", "super-secret-value")
        monkeypatch.setattr(
            "prefect.events.clients.PrefectEventsClient",
            AssertingEventsClient,
        )

        api_key_name = f"api-key-{uuid.uuid4()}"
        await Secret(value="my-secret-api-key").save(name=api_key_name)

        db_password_name = f"db_password_{uuid.uuid4()}"
        async with get_client() as client:
            await client._client.post(
                "/variables/",
                json={"name": db_password_name, "value": "secret-password"},
            )

        def fake_step(
            *, script: str, api_key: str, password: str, env_secret: str
        ) -> dict[str, str]:
            assert api_key == "my-secret-api-key"
            assert password == "secret-password"
            assert env_secret == "super-secret-value"
            return {"result": "success"}

        monkeypatch.setattr(
            "prefect.deployments.steps.run_shell_script",
            fake_step,
        )

        steps = [
            {
                "prefect.deployments.steps.run_shell_script": {
                    "script": "echo 'test'",
                    "api_key": f"{{{{ prefect.blocks.secret.{api_key_name} }}}}",
                    "password": f"{{{{ prefect.variables.{db_password_name} }}}}",
                    "env_secret": "{{ $SECRET_ENV_VAR }}",
                    "id": "step-with-secrets",
                }
            }
        ]

        output = await run_steps(steps, {})

        assert output["result"] == "success"
        assert AssertingEventsClient.last
        events = [
            e
            for client in AssertingEventsClient.all
            if hasattr(client, "events")
            for e in client.events
            if f"prefect.flow-run.{flow_run_id}" in str(e.resource)
        ]
        assert len(events) == 1
        event = events[0]
        assert event.event == "prefect.flow-run.pull-step.executed"

        # Payload is the step itself, not a list of steps
        payload = event.payload
        assert payload["index"] == 0
        assert payload["id"] == "step-with-secrets"

        step_inputs = payload["inputs"]
        assert (
            step_inputs["api_key"] == f"{{{{ prefect.blocks.secret.{api_key_name} }}}}"
        )
        assert (
            step_inputs["password"] == f"{{{{ prefect.variables.{db_password_name} }}}}"
        )
        assert step_inputs["env_secret"] == "{{ $SECRET_ENV_VAR }}"

        assert "my-secret-api-key" not in str(payload)
        assert "secret-password" not in str(payload)
        assert "super-secret-value" not in str(payload)

    @pytest.mark.usefixtures("clean_asserting_events_client")
    async def test_run_steps_includes_deployment_as_related_resource(
        self, monkeypatch: pytest.MonkeyPatch
    ):
        from prefect.events.clients import AssertingEventsClient

        flow_run_id = str(uuid.uuid4())
        deployment_id = str(uuid.uuid4())
        monkeypatch.setenv("PREFECT__FLOW_RUN_ID", flow_run_id)
        monkeypatch.setattr(
            "prefect.events.clients.PrefectEventsClient",
            AssertingEventsClient,
        )

        def fake_step(*, script: str) -> dict[str, str]:
            return {"result": "success"}

        monkeypatch.setattr(
            "prefect.deployments.steps.run_shell_script",
            fake_step,
        )

        steps = [
            {
                "prefect.deployments.steps.run_shell_script": {
                    "script": "echo 'test'",
                    "id": "test-step",
                }
            }
        ]

        mock_deployment = Mock()
        mock_deployment.id = deployment_id

        output = await run_steps(steps, {}, deployment=mock_deployment)

        assert output["result"] == "success"
        assert AssertingEventsClient.last
        events = [
            e
            for client in AssertingEventsClient.all
            if hasattr(client, "events")
            for e in client.events
            if f"prefect.flow-run.{flow_run_id}" in str(e.resource)
        ]
        assert len(events) == 1
        event = events[0]
        assert event.event == "prefect.flow-run.pull-step.executed"

        related = event.related
        assert related is not None
        assert len(related) == 1
        assert dict(related[0]) == {
            "prefect.resource.id": f"prefect.deployment.{deployment_id}",
            "prefect.resource.role": "deployment",
        }

    async def test_run_steps_runs_multiple_steps(self):
        steps = [
            {
                "prefect.deployments.steps.run_shell_script": {
                    "script": "echo 'this is a test'",
                    "id": "why_not_to_panic",
                }
            },
            {
                "prefect.deployments.steps.run_shell_script": {
                    "script": r"echo Don\'t Panic: {{ why_not_to_panic.stdout }}"
                }
            },
        ]
        step_outputs = await run_steps(steps, {})
        assert step_outputs == {
            "why_not_to_panic": {
                "stdout": "this is a test",
                "stderr": "",
            },
            "stdout": "Don't Panic: this is a test",
            "stderr": "",
        }

    async def test_run_steps_handles_error_gracefully(self, variables):
        steps = [
            {
                "prefect.deployments.steps.run_shell_script": {
                    "script": "echo 'this is a test'",
                    "id": "why_not_to_panic",
                }
            },
            {
                "nonexistent.module": {
                    "__fn": lambda x: x * 2,
                    "value": "{{ step_output_1 }}",
                }
            },
        ]
        with pytest.raises(StepExecutionError, match="nonexistent.module"):
            await run_steps(steps, {})

    async def test_run_steps_prints_step_names(
        self,
    ):
        mock_print = MagicMock()
        steps = [
            {
                "prefect.deployments.steps.run_shell_script": {
                    "script": "echo 'this is a test'",
                    "id": "why_not_to_panic",
                }
            },
            {
                "prefect.deployments.steps.run_shell_script": {
                    "script": (
                        'bash -c echo "Don\'t Panic: {{ why_not_to_panic.stdout }}"'
                    )
                }
            },
        ]
        await run_steps(steps, {}, print_function=mock_print)
        mock_print.assert_any_call(" > Running run_shell_script step...")

    async def test_run_steps_prints_deprecation_warnings(self, monkeypatch):
        def func(*args, **kwargs):
            warnings.warn("this is a warning", DeprecationWarning)
            return {}

        monkeypatch.setattr("prefect.deployments.steps.run_shell_script", func)

        mock_print = MagicMock()
        steps = [
            {
                "prefect.deployments.steps.run_shell_script": {
                    "script": "echo 'this is a test'",
                    "id": "why_not_to_panic",
                }
            },
        ]
        await run_steps(steps, {}, print_function=mock_print)
        mock_print.assert_any_call("this is a warning", style="yellow")

    async def test_run_steps_prints_prefect_deprecation_warnings(self, monkeypatch):
        def func(*args, **kwargs):
            warnings.warn("this is a warning", PrefectDeprecationWarning)
            return {}

        monkeypatch.setattr("prefect.deployments.steps.run_shell_script", func)

        mock_print = MagicMock()
        steps = [
            {
                "prefect.deployments.steps.run_shell_script": {
                    "script": "echo 'this is a test'",
                    "id": "why_not_to_panic",
                }
            },
        ]
        await run_steps(steps, {}, print_function=mock_print)
        mock_print.assert_any_call("this is a warning", style="yellow")

    async def test_run_steps_can_print_warnings_without_style(self, monkeypatch):
        def func(*args, **kwargs):
            warnings.warn("this is a warning", PrefectDeprecationWarning)
            return {}

        monkeypatch.setattr("prefect.deployments.steps.run_shell_script", func)

        # raise an exception when style is passed. exception type is irrelevant
        mock_print = MagicMock(
            side_effect=lambda *args, **kwargs: 1 / 0 if kwargs.get("style") else None
        )
        steps = [
            {
                "prefect.deployments.steps.run_shell_script": {
                    "script": "echo 'this is a test'",
                    "id": "why_not_to_panic",
                }
            },
        ]
        await run_steps(steps, {}, print_function=mock_print)
        mock_print.assert_any_call("this is a warning")

    async def test_run_steps_uses_print_function_without_logger(self):
        """Test that run_steps uses print_function (not logger) when no logger
        is provided, and does not emit lifecycle log messages."""
        mock_print = MagicMock()

        steps = [
            {
                "prefect.deployments.steps.run_shell_script": {
                    "script": "echo 'hello'",
                }
            },
        ]

        await run_steps(steps, {}, print_function=mock_print)

        # print_function should have been called with the step name
        mock_print.assert_any_call(" > Running run_shell_script step...")

    async def test_run_steps_logs_lifecycle_with_provided_logger(self):
        """Test that run_steps uses a provided logger for lifecycle messages."""
        mock_logger = MagicMock()

        steps = [
            {
                "prefect.deployments.steps.run_shell_script": {
                    "script": "echo 'test'",
                }
            },
        ]

        await run_steps(steps, {}, logger=mock_logger)

        # Verify the provided logger was used for lifecycle messages
        start_logged = any(
            "Executing deployment step: %s" in str(c)
            for c in mock_logger.info.call_args_list
        )
        complete_logged = any(
            "Deployment step '%s' completed successfully" in str(c)
            for c in mock_logger.info.call_args_list
        )
        all_complete_logged = any(
            "All deployment steps completed successfully" in str(c)
            for c in mock_logger.info.call_args_list
        )

        assert start_logged, (
            f"Expected start log, got: {mock_logger.info.call_args_list}"
        )
        assert complete_logged, (
            f"Expected complete log, got: {mock_logger.info.call_args_list}"
        )
        assert all_complete_logged, (
            f"Expected all-complete log, got: {mock_logger.info.call_args_list}"
        )
        completion_call = next(
            call
            for call in mock_logger.info.call_args_list
            if "completed successfully" in str(call)
        )
        assert completion_call.args[0] == (
            "Deployment step '%s' completed successfully in %.2f seconds"
        )
        assert completion_call.args[2] >= 0

    async def test_run_steps_warns_when_a_pull_step_is_slow(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(
            "prefect.deployments.steps.core._SLOW_PULL_WARNING_TIMEOUT_SECONDS",
            0,
        )

        def slow_step(**kwargs: Any) -> dict[str, Any]:
            time.sleep(0.02)
            return {}

        monkeypatch.setattr(
            "prefect.deployments.steps.run_shell_script",
            slow_step,
        )
        logger = MagicMock()

        await run_steps(
            [{"prefect.deployments.steps.run_shell_script": {"script": ""}}],
            logger=logger,
            flow_run=Mock(id=None),
        )

        warning_call = logger.warning.call_args
        assert warning_call is not None
        assert "Deployment pull step '%s' has been running" in warning_call.args[0]
        assert warning_call.args[1:] == ("run_shell_script", 0)
        assert "narrower storage URL" in warning_call.args[0]

    async def test_run_steps_does_not_warn_for_a_non_pull_step(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(
            "prefect.deployments.steps.core._SLOW_PULL_WARNING_TIMEOUT_SECONDS",
            0,
        )

        def slow_step(**kwargs: Any) -> dict[str, Any]:
            time.sleep(0.02)
            return {}

        monkeypatch.setattr(
            "prefect.deployments.steps.run_shell_script",
            slow_step,
        )
        logger = MagicMock()

        await run_steps(
            [{"prefect.deployments.steps.run_shell_script": {"script": ""}}],
            logger=logger,
        )

        logger.warning.assert_not_called()

    async def test_run_steps_cancels_a_pull_step_when_warning_logging_fails(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        step_started = asyncio.Event()
        step_cancelled = asyncio.Event()

        async def blocking_step(
            step: dict[str, Any], upstream_outputs: dict[str, Any] | None = None
        ) -> dict[str, Any]:
            step_started.set()
            try:
                await asyncio.Future()
            finally:
                step_cancelled.set()

        monkeypatch.setattr(
            "prefect.deployments.steps.core._SLOW_PULL_WARNING_TIMEOUT_SECONDS",
            0.01,
        )
        monkeypatch.setattr(
            "prefect.deployments.steps.core.run_step",
            blocking_step,
        )
        logger = MagicMock()
        logger.warning.side_effect = RuntimeError("logger failed")
        run_steps_task = asyncio.create_task(
            run_steps(
                [{"prefect.deployments.steps.run_shell_script": {"script": ""}}],
                logger=logger,
                flow_run=Mock(id=None),
            )
        )
        await step_started.wait()

        with pytest.raises(StepExecutionError):
            await run_steps_task

        assert step_cancelled.is_set()

    async def test_run_steps_cancels_a_pull_step_when_its_caller_is_cancelled(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        step_started = asyncio.Event()
        step_cancelled = asyncio.Event()

        async def blocking_step(
            step: dict[str, Any], upstream_outputs: dict[str, Any] | None = None
        ) -> dict[str, Any]:
            step_started.set()
            try:
                await asyncio.Future()
            finally:
                step_cancelled.set()

        monkeypatch.setattr(
            "prefect.deployments.steps.core.run_step",
            blocking_step,
        )
        run_steps_task = asyncio.create_task(
            run_steps(
                [{"prefect.deployments.steps.run_shell_script": {"script": ""}}],
                logger=MagicMock(),
                flow_run=Mock(id=None),
            )
        )
        await step_started.wait()

        run_steps_task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await run_steps_task

        assert step_cancelled.is_set()

    async def test_run_steps_no_complete_log_on_failure(self, monkeypatch):
        """Test that the all-complete log is NOT emitted when a step fails."""
        mock_logger = MagicMock()

        def failing_step(**kwargs):
            raise RuntimeError("boom")

        monkeypatch.setattr(
            "prefect.deployments.steps.run_shell_script",
            failing_step,
        )

        steps = [
            {
                "prefect.deployments.steps.run_shell_script": {
                    "script": "echo 'test'",
                }
            },
        ]

        with pytest.raises(StepExecutionError):
            await run_steps(steps, {}, logger=mock_logger)

        all_complete_logged = any(
            "All deployment steps completed successfully" in str(c)
            for c in mock_logger.info.call_args_list
        )
        assert not all_complete_logged, (
            f"Expected no all-complete log, got: {mock_logger.info.call_args_list}"
        )

    async def test_run_steps_does_not_probe_cwd_without_step_observer(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ):
        recovery_directory = tmp_path / "recovered"
        doomed_directory = tmp_path / "doomed"
        doomed_directory.mkdir()

        def remove_current_directory() -> dict[str, str]:
            current_directory = Path.cwd()
            shutil.rmtree(current_directory)
            return {}

        def set_working_directory(directory: str) -> dict[str, str]:
            Path(directory).mkdir(parents=True, exist_ok=True)
            os.chdir(directory)
            return {"directory": str(Path(directory).resolve())}

        monkeypatch.setattr(
            "prefect.deployments.steps.core._get_function_for_step",
            lambda fqn, requires=None: {
                "tests.remove_current_directory": remove_current_directory,
                "tests.set_working_directory": set_working_directory,
            }[fqn],
        )
        monkeypatch.setattr(
            "prefect.deployments.steps.core._safe_current_working_directory",
            lambda: (_ for _ in ()).throw(
                AssertionError("cwd should not be probed without a step observer")
            ),
        )

        steps = [
            {"tests.remove_current_directory": {}},
            {"tests.set_working_directory": {"directory": str(recovery_directory)}},
        ]

        with tmpchdir(doomed_directory):
            output = await run_steps(steps, {})

        assert output["directory"] == str(recovery_directory.resolve())

    async def test_step_observer_allows_deleted_cwd_after_successful_step(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ):
        recovery_directory = tmp_path / "recovered"
        doomed_directory = tmp_path / "doomed"
        doomed_directory.mkdir()
        callback = MagicMock()

        def remove_current_directory(return_directory: str) -> dict[str, str]:
            current_directory = Path.cwd()
            shutil.rmtree(current_directory)
            return {"directory": return_directory}

        monkeypatch.setattr(
            "prefect.deployments.steps.core._get_function_for_step",
            lambda fqn, requires=None: {
                "tests.remove_current_directory": remove_current_directory,
            }[fqn],
        )

        with tmpchdir(doomed_directory), _observe_step_completion(callback):
            output = await run_steps(
                [
                    {
                        "tests.remove_current_directory": {
                            "return_directory": str(recovery_directory)
                        }
                    }
                ],
                {},
            )

        assert output["directory"] == str(recovery_directory)
        callback.assert_called_once_with(
            {
                "tests.remove_current_directory": {
                    "return_directory": str(recovery_directory)
                }
            },
            {"directory": str(recovery_directory)},
            doomed_directory.resolve(),
            None,
        )


class MockCredentials:
    def __init__(
        self, token: str, username: Optional[str] = None, password: Optional[str] = None
    ):
        self.token = token
        self.username = username
        self.password = password

        self.data = {
            "value": {
                "token": self.token,
                "username": self.username,
                "password": self.password,
            }
        }

    async def save(self, name: str):
        pass

    async def load(self, name: str):
        return MockCredentials(token="mock-token")


@pytest.fixture
def git_repository_mock(monkeypatch):
    git_repository_mock = MagicMock()
    pull_code_mock = AsyncMock()
    git_repository_mock.return_value.pull_code = pull_code_mock
    git_repository_mock.return_value.destination = Path.cwd() / "repo"
    monkeypatch.setattr(
        "prefect.deployments.steps.pull.GitRepository",
        git_repository_mock,
    )
    return git_repository_mock


class TestSetWorkingDirectory:
    def test_set_working_directory_returns_absolute_path_with_relative_input(
        self, tmp_path: Path
    ):
        """Test that set_working_directory returns absolute path when given relative path."""
        # Create a subdirectory
        subdir = tmp_path / "subdir"
        subdir.mkdir()

        with tmpchdir(tmp_path):
            # Call set_working_directory with relative path
            result = set_working_directory("subdir")

            # Verify it returns the absolute path
            assert result["directory"] == str(subdir.resolve())
            assert os.path.isabs(result["directory"])
            assert os.getcwd() == str(subdir.resolve())

    def test_set_working_directory_returns_absolute_path_with_absolute_input(
        self, tmp_path: Path
    ):
        """Test that set_working_directory returns absolute path when given absolute path."""
        # Create a subdirectory
        subdir = tmp_path / "subdir"
        subdir.mkdir()

        # Store original cwd to verify it's restored
        original_cwd = os.getcwd()

        # Call set_working_directory with absolute path
        result = set_working_directory(str(subdir))

        # Verify it returns the same absolute path
        assert result["directory"] == str(subdir.resolve())
        assert os.path.isabs(result["directory"])
        assert os.getcwd() == str(subdir.resolve())

        # Clean up by restoring the original working directory
        os.chdir(original_cwd)


class TestGitCloneStep:
    async def test_git_clone_rejects_option_like_branch(self):
        with pytest.raises(ValueError, match="Branch names cannot start with '-'"):
            await run_step(
                {
                    "prefect.deployments.steps.git_clone": {
                        "repository": "https://github.com/org/repo.git",
                        "branch": "--upload-pack=touch /tmp/pwned",
                    }
                }
            )

    async def test_git_clone(self, git_repository_mock):
        output = await run_step(
            {
                "prefect.deployments.steps.git_clone": {
                    "repository": "https://github.com/org/repo.git",
                }
            }
        )
        assert output["directory"] == "repo"
        git_repository_mock.assert_called_once_with(
            url="https://github.com/org/repo.git",
            credentials=None,
            branch=None,
            commit_sha=None,
            include_submodules=False,
            directories=None,
            name=None,
        )
        git_repository_mock.return_value.pull_code.assert_awaited_once()

    async def test_git_clone_include_submodules(self, git_repository_mock):
        output = await run_step(
            {
                "prefect.deployments.steps.git_clone": {
                    "repository": "https://github.com/org/has-submodules.git",
                    "include_submodules": True,
                }
            }
        )
        assert output["directory"] == "repo"
        git_repository_mock.assert_called_once_with(
            url="https://github.com/org/has-submodules.git",
            credentials=None,
            branch=None,
            commit_sha=None,
            include_submodules=True,
            directories=None,
            name=None,
        )
        git_repository_mock.return_value.pull_code.assert_awaited_once()

    async def test_git_clone_with_access_token(self, git_repository_mock):
        token_name = f"my-access-token-{uuid.uuid4()}"
        await Secret(value="my-access-token").save(name=token_name)
        await run_step(
            {
                "prefect.deployments.steps.git_clone": {
                    "repository": "https://github.com/org/repo.git",
                    "access_token": f"{{{{ prefect.blocks.secret.{token_name} }}}}",
                }
            }
        )
        git_repository_mock.assert_called_once_with(
            url="https://github.com/org/repo.git",
            credentials={"access_token": "my-access-token"},
            branch=None,
            commit_sha=None,
            include_submodules=False,
            directories=None,
            name=None,
        )
        git_repository_mock.return_value.pull_code.assert_awaited_once()

    async def test_git_clone_with_credentials(self, git_repository_mock):
        slug = f"mockgitcredentials-{uuid.uuid4().hex[:8]}"

        class MockGitCredentials(Block):
            _block_type_slug = slug
            username: str
            password: str

        creds_name = f"my-credentials-{uuid.uuid4()}"
        await MockGitCredentials(username="marvin42", password="hunter2").save(
            name=creds_name
        )
        await run_step(
            {
                "prefect.deployments.steps.git_clone": {
                    "repository": "https://github.com/org/repo.git",
                    "credentials": (f"{{{{ prefect.blocks.{slug}.{creds_name} }}}}"),
                }
            }
        )
        git_repository_mock.assert_called_once_with(
            url="https://github.com/org/repo.git",
            credentials={"username": "marvin42", "password": "hunter2"},
            branch=None,
            commit_sha=None,
            include_submodules=False,
            directories=None,
            name=None,
        )
        git_repository_mock.return_value.pull_code.assert_awaited_once()

    async def test_git_clone_retry(self, monkeypatch, caplog):
        mock_git_repo = MagicMock()
        mock_git_repo.return_value.pull_code = AsyncMock(
            side_effect=[
                RuntimeError("Octocat went out to lunch"),
                RuntimeError("Octocat is playing chess in the break room"),
                None,  # Successful on third attempt
            ]
        )
        mock_git_repo.return_value.destination.relative_to.return_value = "repo"
        monkeypatch.setattr(
            "prefect.deployments.steps.pull.GitRepository", mock_git_repo
        )

        async def mock_sleep(seconds):
            pass

        monkeypatch.setattr("asyncio.sleep", mock_sleep)

        with caplog.at_level("WARNING"):
            result = await agit_clone(repository="https://github.com/org/repo.git")

        assert "Octocat went out to lunch" in caplog.text
        assert "Octocat is playing chess in the break room" in caplog.text

        assert result == {"directory": "repo"}

        expected_call = call(
            url="https://github.com/org/repo.git",
            credentials=None,
            branch=None,
            commit_sha=None,
            include_submodules=False,
            directories=None,
            name=None,
        )

        assert mock_git_repo.call_args_list == [expected_call]

    async def test_git_clone_with_commit_sha(self, git_repository_mock):
        output = await agit_clone(
            repository="https://github.com/org/repo.git",
            commit_sha="1234567890",
        )
        assert output["directory"] == "repo"
        git_repository_mock.assert_called_once_with(
            url="https://github.com/org/repo.git",
            credentials=None,
            branch=None,
            commit_sha="1234567890",
            include_submodules=False,
            directories=None,
            name=None,
        )
        git_repository_mock.return_value.pull_code.assert_awaited_once()

    async def test_agit_clone_basic(self, git_repository_mock):
        """Test basic async git clone functionality"""
        output = await agit_clone(repository="https://github.com/org/repo.git")

        assert output["directory"] == "repo"
        git_repository_mock.assert_called_once_with(
            url="https://github.com/org/repo.git",
            credentials=None,
            branch=None,
            commit_sha=None,
            include_submodules=False,
            directories=None,
            name=None,
        )
        git_repository_mock.return_value.pull_code.assert_awaited_once()

    async def test_agit_clone_with_all_options(self, git_repository_mock):
        """Test async git clone with all options specified"""
        await Secret(value="my-access-token").save(name="test-token")

        output = await agit_clone(
            repository="https://github.com/org/repo.git",
            branch="dev",
            include_submodules=True,
            access_token="my-access-token",
            directories=None,
        )

        assert output["directory"] == "repo"
        git_repository_mock.assert_called_once_with(
            url="https://github.com/org/repo.git",
            credentials={"access_token": "my-access-token"},
            branch="dev",
            commit_sha=None,
            include_submodules=True,
            directories=None,
            name=None,
        )
        git_repository_mock.return_value.pull_code.assert_awaited_once()

    async def test_agit_clone_with_credentials_block(self, git_repository_mock):
        """Test async git clone with credentials block"""

        class MockGitCredentials(Block):
            username: str
            password: str

        creds = MockGitCredentials(username="marvin42", password="hunter2")

        output = await agit_clone(
            repository="https://github.com/org/repo.git", credentials=creds
        )

        assert output["directory"] == "repo"
        git_repository_mock.assert_called_once_with(
            url="https://github.com/org/repo.git",
            credentials=creds,
            branch=None,
            commit_sha=None,
            include_submodules=False,
            directories=None,
            name=None,
        )
        git_repository_mock.return_value.pull_code.assert_awaited_once()

    async def test_agit_clone_raises_on_both_auth_methods(self):
        """Test that providing both access_token and credentials raises an error"""
        with pytest.raises(
            ValueError,
            match="Please provide either an access token or credentials but not both",
        ):
            await agit_clone(
                repository="https://github.com/org/repo.git",
                access_token="token",
                credentials=MagicMock(),
            )

    async def test_agit_clone_retry(self, monkeypatch, caplog):
        """Test retry behavior of async git clone"""
        mock_git_repo = MagicMock()
        mock_git_repo.return_value.pull_code = AsyncMock(
            side_effect=[
                RuntimeError("Network timeout"),
                RuntimeError("Server busy"),
                None,  # Success on third try
            ]
        )
        mock_git_repo.return_value.destination.relative_to.return_value = "repo"
        monkeypatch.setattr(
            "prefect.deployments.steps.pull.GitRepository", mock_git_repo
        )

        async def mock_sleep(seconds):
            pass

        monkeypatch.setattr("asyncio.sleep", mock_sleep)

        with caplog.at_level("WARNING"):
            result = await agit_clone(repository="https://github.com/org/repo.git")

        assert result == {"directory": "repo"}
        assert mock_git_repo.return_value.pull_code.await_count == 3
        assert "Network timeout" in caplog.text
        assert "Server busy" in caplog.text

    async def test_agit_clone_via_steps(self, monkeypatch, caplog):
        """Test that async-only steps work when called via step syntax"""
        mock_git_repo = MagicMock()
        mock_git_repo.return_value.pull_code = AsyncMock(
            side_effect=[
                RuntimeError("Network timeout"),
                RuntimeError("Server busy"),
                None,  # Success on third try
            ]
        )
        mock_git_repo.return_value.destination.relative_to.return_value = "repo"
        monkeypatch.setattr(
            "prefect.deployments.steps.pull.GitRepository", mock_git_repo
        )

        async def mock_sleep(seconds):
            pass

        monkeypatch.setattr("asyncio.sleep", mock_sleep)

        with caplog.at_level("WARNING"):
            result = await run_step(
                {
                    "prefect.deployments.steps.pull.agit_clone": {
                        "repository": "https://github.com/org/repo.git"
                    }
                }
            )

        assert result == {"directory": "repo"}
        assert mock_git_repo.return_value.pull_code.await_count == 3
        assert "Network timeout" in caplog.text
        assert "Server busy" in caplog.text

        expected_call = call(
            url="https://github.com/org/repo.git",
            credentials=None,
            branch=None,
            commit_sha=None,
            include_submodules=False,
            directories=None,
            name=None,
        )
        assert mock_git_repo.call_args_list == [expected_call]


class TestPullFromRemoteStorage:
    @pytest.fixture
    def remote_storage_mock(self, monkeypatch):
        remote_storage_mock = MagicMock()
        pull_code_mock = AsyncMock()
        remote_storage_mock.return_value.pull_code = pull_code_mock
        remote_storage_mock.return_value.destination = Path.cwd() / "bucket" / "folder"
        monkeypatch.setattr(
            "prefect.deployments.steps.pull.RemoteStorage",
            remote_storage_mock,
        )
        return remote_storage_mock

    @pytest.fixture
    def mock_install_packages(self, monkeypatch):
        mock_install_packages = MagicMock()
        monkeypatch.setattr(
            "prefect.deployments.steps.core.install_packages",
            mock_install_packages,
        )
        return mock_install_packages

    @pytest.fixture
    def import_module_mock(self, monkeypatch):
        import_module_mock = MagicMock(side_effect=ImportError())
        monkeypatch.setattr(
            "prefect.deployments.steps.core.import_module",
            import_module_mock,
        )
        return import_module_mock

    async def test_pull_from_remote_storage(
        self, remote_storage_mock, mock_install_packages, import_module_mock
    ):
        output = await run_step(
            {
                "prefect.deployments.steps.pull_from_remote_storage": {
                    "requires": "s3fs<3.0",
                    "url": "s3://bucket/folder",
                    "key": "my-access-key-id",
                    "secret": "my-secret-access-key",
                }
            }
        )
        assert output["directory"] == "bucket/folder"
        import_module_mock.assert_called_once_with("s3fs")
        mock_install_packages.assert_called_once_with(["s3fs<3.0"], stream_output=True)
        remote_storage_mock.assert_called_once_with(
            "s3://bucket/folder",
            key="my-access-key-id",
            secret="my-secret-access-key",
        )
        remote_storage_mock.return_value.pull_code.assert_awaited_once()


class TestRunShellScript:
    @pytest.mark.parametrize("option", ["shell", "expand_env_vars", "stream_output"])
    async def test_invalid_command_option(self, option: str):
        with pytest.raises(ValueError, match="valid boolean"):
            await run_step(
                {
                    "prefect.deployments.steps.run_shell_script": {
                        "script": "echo hello",
                        option: "not-a-boolean",
                    }
                }
            )

    @pytest.mark.skipif(sys.platform == "win32", reason="Windows always uses cmd.exe")
    @pytest.mark.parametrize(
        "shell,expand,expected",
        [
            ("false", "false", "$GREETING"),
            ("true", "false", "hello"),
            ("false", "true", "hello"),
        ],
    )
    async def test_templated_command_options(
        self, shell: str, expand: str, expected: str
    ):
        result = await run_step(
            {
                "prefect.deployments.steps.run_shell_script": {
                    "script": "echo $GREETING",
                    "env": {"GREETING": "hello"},
                    "shell": "{{ options.shell }}",
                    "expand_env_vars": "{{ options.expand }}",
                }
            },
            upstream_outputs={"options": {"shell": shell, "expand": expand}},
        )
        assert result["stdout"] == expected

    async def test_run_shell_script_single_command(self, capsys):
        result = await run_shell_script("echo Hello World", stream_output=True)
        assert result["stdout"] == "Hello World"
        assert result["stderr"] == ""

        # Validate the output was streamed to the console
        out, err = capsys.readouterr()
        assert out.strip() == "Hello World"
        assert err == ""

    async def test_run_shell_script_multiple_commands(self, capsys):
        script = """
        echo First Line
        echo Second Line
        """
        result = await run_shell_script(script, stream_output=True)
        assert result["stdout"] == "First Line\nSecond Line"
        assert result["stderr"] == ""

        # Validate the output was streamed to the console
        out, err = capsys.readouterr()
        assert out.strip() == "First Line\nSecond Line"
        assert err == ""

    @pytest.mark.skipif(
        sys.platform == "win32", reason="stderr redirect does not work on Windows"
    )
    async def test_run_shell_script_stderr(self, capsys):
        script = "bash -c '>&2 echo Error Message'"
        result = await run_shell_script(script, stream_output=True)
        assert result["stdout"] == ""
        assert result["stderr"] == "Error Message"

        # Validate the error was streamed to the console
        out, err = capsys.readouterr()
        assert out == ""
        assert err.strip() == "Error Message"

    @pytest.mark.parametrize(
        "script,expected",
        [
            ("bash -c 'echo $TEST_ENV_VAR'", "Test Value"),
            ("echo $TEST_ENV_VAR", "$TEST_ENV_VAR"),
        ],
    )
    async def test_run_shell_script_with_env(self, script, expected, capsys):
        result = await run_shell_script(
            script, env={"TEST_ENV_VAR": "Test Value"}, stream_output=True
        )
        assert result["stdout"] == expected
        assert result["stderr"] == ""

        # Validate the output was streamed to the console
        out, err = capsys.readouterr()
        assert out.strip() == expected
        assert err == ""

    @pytest.mark.parametrize(
        "script",
        [
            "echo $DUMMY_ENV_VAR",
            "bash -c 'echo $DUMMY_ENV_VAR'",
        ],
    )
    async def test_run_shell_script_expand_env(self, script, capsys, set_dummy_env_var):
        result = await run_shell_script(
            script,
            expand_env_vars=True,
            stream_output=True,
        )

        assert result["stdout"] == "dummy"
        assert result["stderr"] == ""

    async def test_run_shell_script_no_expand_env(self, capsys, set_dummy_env_var):
        result = await run_shell_script(
            "echo $DUMMY_ENV_VAR",
            stream_output=True,
        )

        assert result["stdout"] == "$DUMMY_ENV_VAR"
        assert result["stderr"] == ""

    async def test_run_shell_script_no_output(self, capsys):
        result = await run_shell_script("echo Hello World", stream_output=False)
        assert result["stdout"] == "Hello World"
        assert result["stderr"] == ""

        # Validate nothing was streamed to the console
        out, err = capsys.readouterr()
        assert out == ""
        assert err == ""

    async def test_run_shell_script_in_directory(self):
        parent_dir = str(Path.cwd().parent)
        result = await run_shell_script(
            "pwd", directory=parent_dir, stream_output=False
        )
        assert result["stdout"] == parent_dir
        assert result["stderr"] == ""

    @pytest.mark.skipif(
        sys.platform != "win32",
        reason="_open_anyio_process errors when mocking OS in test context",
    )
    async def test_run_shell_script_split_on_windows(self, monkeypatch):
        # return type needs to be mocked to avoid TypeError
        shex_split_mock = MagicMock(return_value=["echo", "Hello", "World"])
        monkeypatch.setattr(
            "prefect.deployments.steps.utility.shlex.split",
            shex_split_mock,
        )
        result = await run_shell_script("echo Hello World")
        # validates that command is parsed as non-posix
        shex_split_mock.assert_called_once_with("echo Hello World", posix=False)
        assert result["stdout"] == "Hello World"
        assert result["stderr"] == ""


class TestRunShellScriptShellMode:
    @pytest.mark.skipif(
        sys.platform == "win32", reason="Pipe operator test requires Unix shell"
    )
    async def test_pipe_operator(self, capsys):
        result = await run_shell_script(
            "echo hello world | tr '[:lower:]' '[:upper:]'",
            shell=True,
            stream_output=True,
        )
        assert result["stdout"] == "HELLO WORLD"
        assert result["stderr"] == ""

        out, _ = capsys.readouterr()
        assert out.strip() == "HELLO WORLD"

    @pytest.mark.skipif(
        sys.platform == "win32", reason="Redirect test requires Unix shell"
    )
    async def test_output_redirect(self, tmp_path):
        outfile = tmp_path / "output.txt"
        await run_shell_script(
            f"echo redirected > {outfile}",
            shell=True,
            stream_output=False,
        )
        assert outfile.read_text().strip() == "redirected"

    @pytest.mark.skipif(
        sys.platform == "win32", reason="Logical operator test requires Unix shell"
    )
    async def test_logical_and_operator(self):
        result = await run_shell_script(
            "echo first && echo second",
            shell=True,
            stream_output=False,
        )
        assert result["stdout"] == "first\nsecond"

    @pytest.mark.skipif(
        sys.platform == "win32", reason="Shell mode test requires Unix shell"
    )
    async def test_shell_mode_with_env(self):
        result = await run_shell_script(
            "echo $MY_VAR | tr '[:lower:]' '[:upper:]'",
            shell=True,
            env={"MY_VAR": "hello"},
            stream_output=False,
        )
        assert result["stdout"] == "HELLO"

    @pytest.mark.skipif(
        sys.platform == "win32", reason="Shell mode test requires Unix shell"
    )
    async def test_shell_mode_with_directory(self):
        parent_dir = str(Path.cwd().parent)
        result = await run_shell_script(
            "pwd | cat",
            shell=True,
            directory=parent_dir,
            stream_output=False,
        )
        assert result["stdout"] == parent_dir

    @pytest.mark.skipif(
        sys.platform == "win32", reason="Shell mode test requires Unix shell"
    )
    async def test_shell_mode_multiline(self):
        script = """
        echo first | tr '[:lower:]' '[:upper:]'
        echo second | tr '[:lower:]' '[:upper:]'
        """
        result = await run_shell_script(script, shell=True, stream_output=False)
        assert result["stdout"] == "FIRST\nSECOND"

    @pytest.mark.skipif(
        sys.platform == "win32", reason="Shell mode test requires Unix shell"
    )
    async def test_shell_mode_failure_raises(self):
        with pytest.raises(RuntimeError, match="failed with error code"):
            await run_shell_script(
                "exit 1",
                shell=True,
                stream_output=False,
            )

    async def test_default_shell_false_preserves_existing_behavior(self, capsys):
        result = await run_shell_script("echo Hello World", stream_output=True)
        assert result["stdout"] == "Hello World"

        out, _ = capsys.readouterr()
        assert out.strip() == "Hello World"


class TestRunShellScriptLogging:
    @staticmethod
    def _python_cmd(code: str, *, posix_executable: bool = False) -> str:
        executable = (
            Path(sys.executable).as_posix() if posix_executable else sys.executable
        )
        return f'"{executable}" -c "{code}"'

    async def test_direct_call_in_flow_preserves_stdio_behavior(
        self,
        caplog: pytest.LogCaptureFixture,
        capsys: pytest.CaptureFixture[str],
    ):
        script = self._python_cmd(
            "import sys; print('flow stdout line'); print('flow stderr line', file=sys.stderr)"
        )

        @flow(log_prints=False)
        async def shell_flow() -> dict[str, str]:
            return await run_shell_script(script, stream_output=True)

        with caplog.at_level(logging.INFO, logger="prefect.flow_runs"):
            result = await shell_flow()

        assert result == {
            "stdout": "flow stdout line",
            "stderr": "flow stderr line",
        }

        flow_messages = [
            record.message
            for record in caplog.records
            if record.name == "prefect.flow_runs"
        ]
        assert "flow stdout line" not in flow_messages
        assert "flow stderr line" not in flow_messages

        out, err = capsys.readouterr()
        assert "flow stdout line" in out
        assert "flow stderr line" in err

    async def test_streams_to_stdout_and_stderr_outside_run_context(
        self,
        caplog: pytest.LogCaptureFixture,
        capsys: pytest.CaptureFixture[str],
    ):
        script = self._python_cmd(
            "import sys; print('outside stdout'); print('outside stderr', file=sys.stderr)"
        )

        with caplog.at_level(logging.INFO, logger="prefect"):
            result = await run_shell_script(script, stream_output=True)

        assert result == {
            "stdout": "outside stdout",
            "stderr": "outside stderr",
        }

        out, err = capsys.readouterr()
        assert out.strip() == "outside stdout"
        assert err.strip() == "outside stderr"

        run_records = [
            record
            for record in caplog.records
            if record.name in {"prefect.flow_runs", "prefect.task_runs"}
        ]
        assert run_records == []

    async def test_falls_back_to_stdio_when_step_logger_filters_level(
        self,
        caplog: pytest.LogCaptureFixture,
        capsys: pytest.CaptureFixture[str],
    ):
        script = self._python_cmd(
            "import sys; print('level stdout'); print('level stderr', file=sys.stderr)"
        )
        flow_run_id = uuid.uuid4()
        step_logger = flow_run_logger(flow_run_id=flow_run_id)

        # WARNING filters INFO (stdout falls back to sys.stdout) while keeping ERROR (stderr logged)
        with caplog.at_level(logging.WARNING, logger="prefect.flow_runs"):
            output = await run_steps(
                [
                    {
                        "prefect.deployments.steps.run_shell_script": {
                            "script": script,
                            "stream_output": True,
                        }
                    }
                ],
                logger=step_logger,
            )

        assert output == {"stdout": "level stdout", "stderr": "level stderr"}
        flow_records = [
            (record.levelno, record.message)
            for record in caplog.records
            if record.name == "prefect.flow_runs"
        ]
        assert (logging.INFO, "level stdout") not in flow_records
        assert (logging.ERROR, "level stderr") in flow_records
        out, _ = capsys.readouterr()
        assert out.strip() == "level stdout"

        # CRITICAL filters both INFO and ERROR, so both streams fall back to stdio
        caplog.clear()
        with caplog.at_level(logging.CRITICAL, logger="prefect.flow_runs"):
            output = await run_steps(
                [
                    {
                        "prefect.deployments.steps.run_shell_script": {
                            "script": script,
                            "stream_output": True,
                        }
                    }
                ],
                logger=step_logger,
            )

        assert output == {"stdout": "level stdout", "stderr": "level stderr"}
        assert [
            record
            for record in caplog.records
            if record.name == "prefect.flow_runs"
            and record.message in {"level stdout", "level stderr"}
        ] == []
        out, err = capsys.readouterr()
        assert out.strip() == "level stdout"
        assert err.strip() == "level stderr"

        # A disabled logger also falls back to stdio for both streams
        disabled_logger = logging.getLogger(f"test.disabled.{uuid.uuid4()}")
        disabled_logger.disabled = True
        output = await run_steps(
            [
                {
                    "prefect.deployments.steps.run_shell_script": {
                        "script": script,
                        "stream_output": True,
                    }
                }
            ],
            logger=disabled_logger,
        )
        assert output == {"stdout": "level stdout", "stderr": "level stderr"}
        out, err = capsys.readouterr()
        assert out.strip() == "level stdout"
        assert err.strip() == "level stderr"

    async def test_falls_back_to_stdio_when_step_logger_lacks_method(
        self,
        capsys: pytest.CaptureFixture[str],
    ):
        class InfoWarningOnlyLogger:
            def __init__(self) -> None:
                self.info_messages: list[str] = []
                self.warning_messages: list[str] = []

            def info(self, msg: str, *args: Any) -> None:
                self.info_messages.append(msg % args if args else msg)

            def warning(self, msg: str, *args: Any) -> None:
                self.warning_messages.append(msg % args if args else msg)

        info_only_logger = InfoWarningOnlyLogger()
        script = self._python_cmd(
            "import sys; print('partial stdout'); print('partial stderr', file=sys.stderr)"
        )

        output = await run_steps(
            [
                {
                    "prefect.deployments.steps.run_shell_script": {
                        "script": script,
                        "stream_output": True,
                    }
                }
            ],
            logger=info_only_logger,
        )

        assert output == {"stdout": "partial stdout", "stderr": "partial stderr"}
        assert "partial stdout" in info_only_logger.info_messages
        out, err = capsys.readouterr()
        assert "partial stdout" not in out
        assert err.strip() == "partial stderr"

        class ErrorOnlyLogger:
            def __init__(self) -> None:
                self.error_messages: list[str] = []

            def error(self, msg: str, *args: Any) -> None:
                self.error_messages.append(msg % args if args else msg)

        error_only_logger = ErrorOnlyLogger()
        with _use_step_logger(error_only_logger):
            result = await run_shell_script(script, stream_output=True)

        assert result == {"stdout": "partial stdout", "stderr": "partial stderr"}
        assert error_only_logger.error_messages == ["partial stderr"]
        out, err = capsys.readouterr()
        assert out.strip() == "partial stdout"
        assert err == ""

    @pytest.mark.parametrize(
        "env_value,should_log",
        [("false", False), ("true", True)],
    )
    async def test_templated_stream_output_env_var_parsed_as_boolean(
        self,
        env_value: str,
        should_log: bool,
        caplog: pytest.LogCaptureFixture,
        capsys: pytest.CaptureFixture[str],
        monkeypatch: pytest.MonkeyPatch,
    ):
        monkeypatch.setenv("STREAM_OUTPUT", env_value)
        script = self._python_cmd(
            "import sys; print('templated stdout'); print('templated stderr', file=sys.stderr)"
        )
        step_logger = flow_run_logger(flow_run_id=uuid.uuid4())

        with caplog.at_level(logging.INFO, logger="prefect.flow_runs"):
            output = await run_steps(
                [
                    {
                        "prefect.deployments.steps.run_shell_script": {
                            "script": script,
                            "stream_output": "{{ $STREAM_OUTPUT }}",
                        }
                    }
                ],
                logger=step_logger,
            )

        assert output == {"stdout": "templated stdout", "stderr": "templated stderr"}
        flow_records = [
            (record.levelno, record.message)
            for record in caplog.records
            if record.name == "prefect.flow_runs"
        ]
        if should_log:
            assert (logging.INFO, "templated stdout") in flow_records
            assert (logging.ERROR, "templated stderr") in flow_records
        else:
            assert (logging.INFO, "templated stdout") not in flow_records
            assert (logging.ERROR, "templated stderr") not in flow_records

        out, err = capsys.readouterr()
        assert "templated stdout" not in out
        assert "templated stderr" not in err

    async def test_stream_output_false_suppresses_run_logger_and_stdio(
        self,
        caplog: pytest.LogCaptureFixture,
        capsys: pytest.CaptureFixture[str],
    ):
        script = self._python_cmd(
            "import sys; print('hidden stdout'); print('hidden stderr', file=sys.stderr)"
        )

        result = await run_shell_script(script, stream_output=False)
        assert result == {
            "stdout": "hidden stdout",
            "stderr": "hidden stderr",
        }
        out, err = capsys.readouterr()
        assert out == ""
        assert err == ""

        step_logger = flow_run_logger(flow_run_id=uuid.uuid4())
        with caplog.at_level(logging.INFO, logger="prefect.flow_runs"):
            await run_steps(
                [
                    {
                        "prefect.deployments.steps.run_shell_script": {
                            "script": script,
                            "stream_output": False,
                        }
                    }
                ],
                logger=step_logger,
            )
        flow_messages = [
            record.message
            for record in caplog.records
            if record.name == "prefect.flow_runs"
        ]
        assert "hidden stdout" not in flow_messages
        assert "hidden stderr" not in flow_messages
        out, _ = capsys.readouterr()
        assert "hidden stdout" not in out

    async def test_multiline_empty_lines_indentation_and_percent_signs(
        self,
        caplog: pytest.LogCaptureFixture,
    ):
        script = self._python_cmd(
            "import sys; "
            "sys.stdout.write('first line\\n\\n   \\n  indented 100% %s\\nno-newline'); "
            "sys.stderr.write('err one\\n\\nerr two')"
        )
        step_logger = flow_run_logger(flow_run_id=uuid.uuid4())

        with caplog.at_level(logging.INFO, logger="prefect.flow_runs"):
            result = await run_steps(
                [
                    {
                        "prefect.deployments.steps.run_shell_script": {
                            "script": script,
                            "stream_output": True,
                        }
                    }
                ],
                logger=step_logger,
            )

        assert "first line" in result["stdout"]
        assert "no-newline" in result["stdout"]
        assert "err two" in result["stderr"]

        info_messages = [
            record.message
            for record in caplog.records
            if record.name == "prefect.flow_runs" and record.levelno == logging.INFO
        ]
        error_messages = [
            record.message
            for record in caplog.records
            if record.name == "prefect.flow_runs" and record.levelno == logging.ERROR
        ]

        assert "first line" in info_messages
        assert "  indented 100% %s" in info_messages
        assert "no-newline" in info_messages
        assert "" not in info_messages
        assert "   " not in info_messages
        assert error_messages == ["err one", "err two"]

    async def test_read_stream_reassembles_split_chunks_and_utf8(self):
        utf8_line = "café\n".encode()
        chunks = iter(
            [
                b"hello ",
                b"world\r",
                b"\n\r\n",
                utf8_line[:4],  # splits the multi-byte 'é' sequence
                utf8_line[4:],
                b"trailing without newline",
                b"",
            ]
        )

        class ChunkedStream:
            async def read(self, _n: int = -1) -> bytes:
                return next(chunks, b"")

        sink = io.StringIO()
        logged: list[str] = []
        await _read_stream(ChunkedStream(), sink, log_fn=logged.append)  # type: ignore[arg-type]

        assert sink.getvalue() == "hello world\r\n\r\ncafé\ntrailing without newline"
        assert logged == ["hello world", "café", "trailing without newline"]

    async def test_read_stream_handles_long_newline_free_chunked_output(self):
        chunk = b"a" * 4096
        chunk_count = 2048  # 8 MiB of newline-free output across 4 KiB reads
        chunks = iter([*(chunk for _ in range(chunk_count)), b"\r", b"\nafter", b""])

        class ChunkedStream:
            async def read(self, _n: int = -1) -> bytes:
                return next(chunks, b"")

        sink = io.StringIO()
        logged: list[str] = []
        await _read_stream(ChunkedStream(), sink, log_fn=logged.append)  # type: ignore[arg-type]

        expected_long_line = "a" * (4096 * chunk_count)
        assert sink.getvalue() == f"{expected_long_line}\r\nafter"
        assert logged == [expected_long_line, "after"]

    async def test_read_stream_flushes_pending_output_on_cancellation(self):
        first_chunk_delivered = asyncio.Event()

        class HangingStream:
            def __init__(self) -> None:
                self._yielded = False

            async def read(self, _n: int = -1) -> bytes:
                if not self._yielded:
                    self._yielded = True
                    return b"waiting on step\r"
                first_chunk_delivered.set()
                await asyncio.Future()
                return b""

        sink = io.StringIO()
        logged: list[str] = []
        reader_task = asyncio.create_task(
            _read_stream(HangingStream(), sink, log_fn=logged.append)  # type: ignore[arg-type]
        )
        await first_chunk_delivered.wait()
        reader_task.cancel()

        with pytest.raises(asyncio.CancelledError):
            await reader_task

        assert sink.getvalue() == "waiting on step\r"
        assert logged == ["waiting on step"]

    @pytest.mark.parametrize("shell_mode", [True, False])
    async def test_both_shell_and_exec_paths_log_to_step_logger(
        self,
        shell_mode: bool,
        caplog: pytest.LogCaptureFixture,
        monkeypatch: pytest.MonkeyPatch,
    ):
        if not shell_mode:
            # Exercise the `create_subprocess_exec` branch even on Windows CI.
            monkeypatch.setattr(
                "prefect.deployments.steps.utility.sys.platform", "linux"
            )

        script = self._python_cmd(
            "import sys; print('mode stdout'); print('mode stderr', file=sys.stderr)",
            posix_executable=not shell_mode,
        )
        step_logger = flow_run_logger(flow_run_id=uuid.uuid4())

        with (
            caplog.at_level(logging.INFO, logger="prefect.flow_runs"),
            _use_step_logger(step_logger),
        ):
            result = await run_shell_script(
                script,
                shell=shell_mode,
                stream_output=True,
            )

        assert result == {"stdout": "mode stdout", "stderr": "mode stderr"}
        flow_records = [
            (record.levelno, record.message)
            for record in caplog.records
            if record.name == "prefect.flow_runs"
        ]
        assert (logging.INFO, "mode stdout") in flow_records
        assert (logging.ERROR, "mode stderr") in flow_records

    async def test_run_steps_forwards_shell_output_to_step_logger_and_resets_context(
        self,
        caplog: pytest.LogCaptureFixture,
        capsys: pytest.CaptureFixture[str],
    ):
        flow_run_id = uuid.uuid4()
        step_logger = flow_run_logger(flow_run_id=flow_run_id)
        script = self._python_cmd(
            "import sys; print('pull stdout'); print('pull stderr', file=sys.stderr)"
        )

        with caplog.at_level(logging.INFO, logger="prefect.flow_runs"):
            output = await run_steps(
                [
                    {
                        "prefect.deployments.steps.run_shell_script": {
                            "script": script,
                            "stream_output": True,
                        }
                    }
                ],
                logger=step_logger,
            )

        assert output == {"stdout": "pull stdout", "stderr": "pull stderr"}
        assert _STEP_LOGGER.get() is None

        flow_records = [
            (record.levelno, record.message, getattr(record, "flow_run_id", None))
            for record in caplog.records
            if record.name == "prefect.flow_runs"
        ]
        assert (logging.INFO, "pull stdout", str(flow_run_id)) in flow_records
        assert (logging.ERROR, "pull stderr", str(flow_run_id)) in flow_records
        # Output forwarded to the step logger should not also write raw lines to sys.stdout.
        out, _ = capsys.readouterr()
        assert "pull stdout" not in out

        failing_script = self._python_cmd("import sys; sys.exit(1)")
        with pytest.raises(StepExecutionError):
            await run_steps(
                [
                    {
                        "prefect.deployments.steps.run_shell_script": {
                            "script": failing_script,
                            "stream_output": True,
                        }
                    }
                ],
                logger=step_logger,
            )
        assert _STEP_LOGGER.get() is None

    @pytest.mark.enable_api_log_handler
    async def test_pull_step_shell_output_persisted_to_api_logs(
        self,
        prefect_client: PrefectClient,
    ):
        flow_run = await prefect_client.create_flow_run(
            flow=flow(lambda: None, name=f"shell-pull-log-flow-{uuid.uuid4()}")
        )

        script = self._python_cmd(
            "import sys; print('ui visible stdout'); print('ui visible stderr', file=sys.stderr)"
        )
        step_logger = flow_run_logger(flow_run)
        await run_steps(
            [
                {
                    "prefect.deployments.steps.run_shell_script": {
                        "script": script,
                        "stream_output": True,
                    }
                }
            ],
            flow_run=flow_run,
            logger=step_logger,
        )
        await APILogHandler.aflush()

        logs = await prefect_client.read_logs(
            log_filter=LogFilter(flow_run_id=LogFilterFlowRunId(any_=[flow_run.id]))
        )
        entries = {(log.level, log.message) for log in logs}
        assert (logging.INFO, "ui visible stdout") in entries
        assert (logging.ERROR, "ui visible stderr") in entries


class MockProcess:
    def __init__(self, returncode=0):
        self.returncode = returncode

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        pass

    async def wait(self):
        pass


class TestPipInstallRequirements:
    async def test_pip_install_reqs_runs_expected_command(self, monkeypatch):
        open_process_mock = MagicMock(return_value=MockProcess(0))
        monkeypatch.setattr(
            "prefect.deployments.steps.utility.open_process",
            open_process_mock,
        )

        mock_stream_capture = AsyncMock()

        monkeypatch.setattr(
            "prefect.deployments.steps.utility._stream_capture_process_output",
            mock_stream_capture,
        )

        await run_step(
            {
                "prefect.deployments.steps.pip_install_requirements": {
                    "id": "pip-install-step"
                }
            }
        )

        open_process_mock.assert_called_once_with(
            [sys.executable, "-m", "pip", "install", "-r", "requirements.txt"],
            cwd=None,
            stderr=ANY,
            stdout=ANY,
        )

    async def test_pip_install_reqs_custom_requirements_file(self, monkeypatch):
        open_process_mock = MagicMock(return_value=MockProcess(0))
        monkeypatch.setattr(
            "prefect.deployments.steps.utility.open_process",
            open_process_mock,
        )

        mock_stream_capture = AsyncMock()

        monkeypatch.setattr(
            "prefect.deployments.steps.utility._stream_capture_process_output",
            mock_stream_capture,
        )

        await run_step(
            {
                "prefect.deployments.steps.pip_install_requirements": {
                    "id": "pip-install-step",
                    "requirements_file": "dev-requirements.txt",
                }
            }
        )

        open_process_mock.assert_called_once_with(
            [sys.executable, "-m", "pip", "install", "-r", "dev-requirements.txt"],
            cwd=None,
            stderr=ANY,
            stdout=ANY,
        )

    async def test_pip_install_reqs_with_directory_step_output_succeeds(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ):
        open_process_mock = MagicMock(return_value=MockProcess(0))
        monkeypatch.setattr(
            "prefect.deployments.steps.utility.open_process",
            open_process_mock,
        )

        mock_stream_capture = AsyncMock()

        monkeypatch.setattr(
            "prefect.deployments.steps.utility._stream_capture_process_output",
            mock_stream_capture,
        )

        # Mock GitRepository so the git_clone step doesn't make real network
        # calls, which can fail due to transient GitHub outages.
        git_repository_mock = MagicMock()
        git_repository_mock.return_value.pull_code = AsyncMock()
        git_repository_mock.return_value.destination = tmp_path / "hello-projects"
        monkeypatch.setattr(
            "prefect.deployments.steps.pull.GitRepository",
            git_repository_mock,
        )

        steps = [
            {
                "prefect.deployments.steps.git_clone": {
                    "id": "clone-step",
                    "repository": "https://github.com/PrefectHQ/hello-projects.git",
                }
            },
            {
                "prefect.deployments.steps.pip_install_requirements": {
                    "id": "pip-install-step",
                    "directory": "{{ clone-step.directory }}",
                    "requirements_file": "requirements.txt",
                }
            },
        ]

        step_outputs = {
            "clone-step": {"directory": "hello-projects"},
            "directory": "hello-projects",
            "pip-install-step": {"stdout": "", "stderr": ""},
            "stdout": "",
            "stderr": "",
        }

        open_process_mock.run.return_value = MagicMock(**step_outputs)

        with tmpchdir(tmp_path):
            output = await run_steps(steps)

        assert output == step_outputs

        open_process_mock.assert_called_once_with(
            [sys.executable, "-m", "pip", "install", "-r", "requirements.txt"],
            cwd="hello-projects",
            stderr=ANY,
            stdout=ANY,
        )

    async def test_pip_install_fails_on_error(self, monkeypatch):
        open_process_mock = MagicMock(return_value=MockProcess(1))
        monkeypatch.setattr(
            "prefect.deployments.steps.utility.open_process",
            open_process_mock,
        )

        mock_stream_capture = AsyncMock()
        mock_stream_capture.side_effect = lambda *args, **kwargs: kwargs[
            "stderr_sink"
        ].write(
            "ERROR: Could not open requirements file: [Errno 2] No such file or directory: 'doesnt-exist.txt'"
        )

        monkeypatch.setattr(
            "prefect.deployments.steps.utility._stream_capture_process_output",
            mock_stream_capture,
        )
        with pytest.raises(RuntimeError) as exc:
            await run_step(
                {
                    "prefect.deployments.steps.pip_install_requirements": {
                        "id": "pip-install-step",
                        "requirements_file": "doesnt-exist.txt",
                    }
                }
            )
        assert (
            "pip_install_requirements failed with error code 1: ERROR: Could not open "
            "requirements file: [Errno 2] No such file or directory: "
            "'doesnt-exist.txt'" in str(exc.value)
        )


class TestPullWithBlock:
    @pytest.fixture
    async def test_block(self, monkeypatch, tmp_path):
        monkeypatch.chdir(str(tmp_path))  # ensures never writes to active directory
        doc_name = f"test-block-{uuid.uuid4().hex[:8]}"

        class FakeStorageBlock(Block):
            _block_type_slug = "fake-storage-block"

            code: str = dedent(
                """\
                from prefect import flow

                @flow
                def test_flow():
                    return 1
                """
            )

            async def get_directory(self, local_path: str):
                (Path(local_path) / "flows.py").write_text(self.code)

        block = FakeStorageBlock()
        await block.save(doc_name)
        return block

    async def test_normal_operation(self, test_block: Block):
        """
        A block type slug and a block document name corresponding
        to a block with the get_directory method can be used
        to pull code into the current working path.
        """
        try:
            output = await run_step(
                {
                    "prefect.deployments.steps.pull_with_block": {
                        "block_type_slug": test_block.get_block_type_slug(),
                        "block_document_name": test_block._block_document_name,
                    }
                }
            )
            assert "directory" in output
            assert Path(f"{output['directory']}/flows.py").read_text() == dedent(
                """\
                from prefect import flow

                @flow
                def test_flow():
                    return 1
                """
            )
        finally:
            if "output" in locals() and "directory" in output:
                shutil.rmtree(f"{output['directory']}")

    async def test_block_not_found(self, caplog):
        """
        When a `pull_with_block` step is run with a block type slug
        and block document name that can't be resolved, `run_step`
        should raise and log a message.
        """
        with pytest.raises(ValueError):
            await run_step(
                {
                    "prefect.deployments.steps.pull_with_block": {
                        "block_type_slug": "in-the",
                        "block_document_name": "wind",
                    }
                }
            )

        assert "Failed to load storage block with slug in-the/wind" in caplog.text
        assert "Verify the block exists and you have access to it" in caplog.text

    async def test_incorrect_type_of_block(self, caplog):
        """
        When a `pull_with_block` step is run with a block that doesn't
        have a `get_directory` method, `run_step` should raise and log
        a message.
        """
        slug = f"wrong-{uuid.uuid4().hex[:8]}"
        doc_name = f"test-block-{uuid.uuid4().hex[:8]}"

        class Wrong(Block):
            _block_type_slug = slug
            square_peg: str = "round_hole"

        block = Wrong()
        await block.save(doc_name)

        with pytest.raises(ValueError):
            await run_step(
                {
                    "prefect.deployments.steps.pull_with_block": {
                        "block_type_slug": block.get_block_type_slug(),
                        "block_document_name": block._block_document_name,
                    }
                }
            )

        assert (
            "Unable to create storage adapter for block"
            f" '{block.get_block_type_slug()}/{block._block_document_name}"
            in caplog.text
        )
