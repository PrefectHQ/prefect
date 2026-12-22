"""
Tests for the PrefectDbtRunner class and related functionality.
"""

import json
import logging
import threading
import time
from pathlib import Path
from typing import Any
from unittest.mock import Mock, patch
from uuid import uuid4

import pytest
from dbt.contracts.graph.manifest import Manifest
from dbt.contracts.graph.nodes import ManifestNode, SourceDefinition
from dbt.contracts.results import NodeStatus, RunExecutionResult, RunStatus
from dbt.node_types import NodeType

try:
    from dbt.contracts.graph.nodes import UnitTestDefinition
except ImportError:
    UnitTestDefinition = None  # type: ignore[assignment,misc]
try:
    from dbt_common.events.base_types import EventLevel, EventMsg
except ImportError:
    from dbt.events.base_types import EventLevel, EventMsg  # type: ignore[no-redef]
from prefect_dbt.core._tracker import NodeTaskTracker
from prefect_dbt.core.runner import PrefectDbtRunner, execute_dbt_node
from prefect_dbt.core.settings import PrefectDbtSettings

from prefect import flow, task
from prefect._internal.concurrency.cancellation import CancelledError
from prefect.assets import Asset
from prefect.assets.core import MAX_ASSET_DESCRIPTION_LENGTH
from prefect.client.orchestration import PrefectClient
from prefect.context import get_run_context, serialize_context
from prefect.tasks import MaterializingTask, Task


@pytest.fixture
def mock_manifest():
    """Create a mock dbt manifest."""
    manifest = Mock(spec=Manifest)
    manifest.nodes = {}
    manifest.sources = {}
    manifest.metadata = Mock()
    manifest.metadata.adapter_type = "snowflake"
    manifest.metadata.project_name = "test_project"
    return manifest


@pytest.fixture
def mock_manifest_node():
    """Create a mock dbt manifest node."""
    node = Mock(spec=ManifestNode)
    node.unique_id = "model.test_project.test_model"
    node.name = "test_model"
    node.resource_type = NodeType.Model
    node.original_file_path = "models/test_model.sql"
    node.relation_name = '"test_db"."test_schema"."test_model"'
    node.config = Mock()
    node.config.meta = {"prefect": {}}
    node.config.materialized = "table"
    node.depends_on = Mock()
    node.depends_on.nodes = []
    node.depends_on_nodes = []
    node.description = "Test model description"
    return node


@pytest.fixture
def mock_source_definition():
    """Create a mock dbt source definition."""
    source = Mock(spec=SourceDefinition)
    source.unique_id = "source.test_project.test_source"
    source.name = "test_source"
    source.resource_type = NodeType.Source
    source.original_file_path = "models/sources.yml"
    source.relation_name = '"test_db"."test_schema"."test_source"'
    source.meta = {"prefect": {}}
    source.depends_on_nodes = []
    source.description = "Test source description"
    return source


@pytest.fixture
def mock_settings():
    """Create mock PrefectDbtSettings."""
    settings = Mock(spec=PrefectDbtSettings)
    settings.target_path = Path("target")
    settings.profiles_dir = Path("profiles")
    settings.project_dir = Path("project")
    settings.log_level = EventLevel.INFO
    return settings


@pytest.fixture
def mock_client():
    """Create a mock Prefect client."""
    return Mock(spec=PrefectClient)


@pytest.fixture
def mock_task_state():
    """Create a mock NodeTaskTracker."""
    task_state = Mock(spec=NodeTaskTracker)
    task_state.get_node_status.return_value = {
        "event_data": {"node_info": {"node_status": "success"}}
    }
    return task_state


@pytest.fixture
def mock_dbt_runner():
    """Create a mock dbt runner."""
    runner = Mock()
    runner.invoke.return_value = Mock(success=True, result=None)
    return runner


@pytest.fixture
def mock_event():
    """Create a mock dbt event."""
    event = Mock(spec=EventMsg)
    event.info = Mock()
    event.info.name = "NodeFinished"
    event.info.msg = "Test message"
    event.data = Mock()
    event.data.node_info = Mock()
    event.data.node_info.unique_id = "model.test_project.test_model"
    return event


@pytest.fixture
def mock_dbt_runner_class():
    """Mock the dbtRunner class."""
    with patch("prefect_dbt.core.runner.dbtRunner") as mock_class:
        mock_instance = Mock()
        mock_class.return_value = mock_instance
        yield mock_class


@pytest.fixture
def mock_settings_context_manager():
    """Mock the settings context manager."""
    with patch.object(PrefectDbtSettings, "resolve_profiles_yml") as mock_cm:
        mock_cm.return_value.__enter__.return_value = "/profiles/dir"
        yield mock_cm


def two_consecutive_items_in_list(item1: Any, item2: Any, list_to_check: list) -> bool:
    """Helper function to check if a mock was called with a param name and its value"""
    return (item1, item2) in zip(list_to_check, list_to_check[1:])


class TestPrefectDbtRunnerInitialization:
    """Test PrefectDbtRunner initialization and configuration."""

    def test_initializes_with_defaults(self, mock_settings):
        """Test that runner initializes with sensible defaults."""
        runner = PrefectDbtRunner(settings=mock_settings)

        assert runner.settings is not None
        assert runner.raise_on_failure is True
        assert runner.client is not None
        assert runner.include_compiled_code is False
        assert runner.disable_assets is False
        assert runner._force_nodes_as_tasks is False

    def test_accepts_custom_configuration(
        self, mock_manifest, mock_settings, mock_client
    ):
        """Test that runner accepts and uses custom configuration."""
        runner = PrefectDbtRunner(
            manifest=mock_manifest,
            settings=mock_settings,
            raise_on_failure=False,
            client=mock_client,
            include_compiled_code=True,
            _force_nodes_as_tasks=True,
        )

        assert runner.settings == mock_settings
        assert runner.raise_on_failure is False
        assert runner.client == mock_client
        assert runner.include_compiled_code is True
        assert runner._force_nodes_as_tasks is True

    def test_property_accessors_work_correctly(self, mock_settings):
        """Test that property accessors return expected values."""
        runner = PrefectDbtRunner(settings=mock_settings)

        # Test that properties access the underlying settings
        assert runner.target_path == mock_settings.target_path
        assert runner.profiles_dir == mock_settings.profiles_dir
        assert runner.project_dir == mock_settings.project_dir
        assert runner.log_level == mock_settings.log_level

    def test_registers_dbt_hooks_via_decorators(self):
        runner = PrefectDbtRunner()

        @runner.on_run_start
        def before_run(ctx):
            return None

        @runner.on_run_end(select="tag:marts")
        def after_run(ctx):
            return None

        @runner.post_model
        def after_model(ctx):
            return None

        assert runner._dbt_hooks["run_start"][0].callback is before_run
        assert runner._dbt_hooks["run_end"][0].callback is after_run
        assert runner._dbt_hooks["run_end"][0].select == "tag:marts"
        assert runner._dbt_hooks["post_model"][0].callback is after_model

    def test_on_run_start_does_not_accept_select_filter(self):
        runner = PrefectDbtRunner()
        on_run_start = getattr(runner, "on_run_start")

        with pytest.raises(TypeError, match="unexpected keyword argument 'select'"):
            on_run_start(select="tag:marts")


class TestPrefectDbtRunnerManifestLoading:
    """Test manifest loading functionality."""

    def test_manifest_must_be_a_regular_file(self, tmp_path: Path):
        target = tmp_path / "target"
        (target / "manifest.json").mkdir(parents=True)
        runner = PrefectDbtRunner(
            settings=PrefectDbtSettings(project_dir=tmp_path, target_path=target)
        )

        with pytest.raises(ValueError, match="regular file"):
            _ = runner.manifest

    @pytest.mark.parametrize("absolute_target", [False, True])
    def test_manifest_loading_success(self, tmp_path: Path, absolute_target: bool):
        """Test successful manifest loading from file."""
        # Create a mock manifest file
        manifest_data = {"nodes": {}, "metadata": {"adapter_type": "snowflake"}}
        manifest_path = tmp_path / "target" / "manifest.json"
        manifest_path.parent.mkdir(parents=True)

        if absolute_target:
            shared = tmp_path / "shared.json"
            shared.write_text(json.dumps(manifest_data))
            manifest_path.symlink_to(shared)
        else:
            manifest_path.write_text(json.dumps(manifest_data))

        settings = PrefectDbtSettings(
            project_dir=tmp_path / "project" if absolute_target else tmp_path,
            target_path=manifest_path.parent if absolute_target else Path("target"),
        )
        runner = PrefectDbtRunner(settings=settings)

        with patch("prefect_dbt.core.runner.Manifest.from_dict") as mock_from_dict:
            mock_manifest = Mock(spec=Manifest)
            mock_from_dict.return_value = mock_manifest

            result = runner.manifest

            assert result == mock_manifest
            mock_from_dict.assert_called_once_with(manifest_data)

    def test_manifest_loading_file_not_found(self, tmp_path: Path):
        """Test that missing manifest file raises appropriate error."""
        runner = PrefectDbtRunner()
        runner._project_dir = tmp_path
        runner._target_path = Path("target")

        with pytest.raises(ValueError, match="Manifest file not found"):
            _ = runner.manifest

    def test_manifest_loading_with_preloaded_manifest(self, mock_manifest):
        """Test that preloaded manifest is used without file access."""
        runner = PrefectDbtRunner(manifest=mock_manifest)

        result = runner.manifest

        assert result == mock_manifest


class TestPrefectDbtRunnerGraphLoading:
    """Test graph loading functionality."""

    def test_graph_loading_creates_linker_and_graph(self, mock_manifest):
        """Test that graph loading creates linker and graph correctly."""
        runner = PrefectDbtRunner(manifest=mock_manifest)

        with (
            patch("prefect_dbt.core.runner.Linker") as mock_linker_class,
            patch("prefect_dbt.core.runner.Graph") as mock_graph_class,
        ):
            mock_linker = Mock()
            mock_linker_class.return_value = mock_linker

            mock_graph = Mock()
            mock_graph_class.return_value = mock_graph

            result = runner.graph

            assert result == mock_graph
            mock_linker.link_graph.assert_called_once_with(mock_manifest)
            mock_graph_class.assert_called_once_with(mock_linker.graph)

    def test_graph_loading_with_test_edges(self, mock_manifest):
        """Test that graph loading can include test edges."""
        runner = PrefectDbtRunner(manifest=mock_manifest)

        with patch.object(runner, "_set_graph_from_manifest") as mock_set_graph:
            runner._set_graph_from_manifest(add_test_edges=True)

            mock_set_graph.assert_called_once_with(add_test_edges=True)


class TestPrefectDbtRunnerProjectName:
    """Test project name functionality."""

    def test_project_name_from_manifest(self, mock_manifest):
        """Test that project name is set from manifest."""
        runner = PrefectDbtRunner(manifest=mock_manifest)
        assert runner.project_name == "test_project"


class TestPrefectDbtRunnerCompiledCode:
    """Test compiled code functionality."""

    def test_get_compiled_code_path_uses_project_name(
        self, tmp_path: Path, mock_manifest, mock_manifest_node
    ):
        """Test that compiled code path uses project name correctly."""
        runner = PrefectDbtRunner(manifest=mock_manifest)
        runner._project_dir = tmp_path
        runner._target_path = Path("target")

        result = runner._get_compiled_code_path(mock_manifest_node)

        expected_path = (
            tmp_path
            / "target"
            / "compiled"
            / "test_project"
            / "models"
            / "test_model.sql"
        )
        assert result == expected_path

    def test_get_compiled_code_returns_empty_when_disabled(self, mock_manifest_node):
        """Test that compiled code returns empty when disabled."""
        runner = PrefectDbtRunner(include_compiled_code=False)

        result = runner._get_compiled_code(mock_manifest_node)

        assert result == ""

    def test_get_compiled_code_truncates_when_exceeding_max_length(
        self, tmp_path: Path, mock_manifest, mock_manifest_node
    ):
        """Test that compiled code is truncated when it exceeds MAX_ASSET_DESCRIPTION_LENGTH."""
        runner = PrefectDbtRunner(manifest=mock_manifest, include_compiled_code=True)
        runner._project_dir = tmp_path
        runner._target_path = Path("target")

        compiled_path = tmp_path / "target" / "compiled" / "test_project" / "models"
        compiled_path.mkdir(parents=True)
        sql_file = compiled_path / "test_model.sql"

        long_sql_content = "SELECT " + "column_name, " * 200
        sql_file.write_text(long_sql_content)

        result = runner._get_compiled_code(mock_manifest_node)

        # Should return the truncated message instead of the full SQL
        expected_message = (
            "\n ### Compiled code\n"
            f"Compiled code for {mock_manifest_node.name} was omitted because it exceeded the "
            f"maximum asset description length of {MAX_ASSET_DESCRIPTION_LENGTH} characters."
        )
        assert result == expected_message
        assert len(result) <= MAX_ASSET_DESCRIPTION_LENGTH

    def test_get_compiled_code_returns_empty_for_source_definition_when_enabled(
        self, mock_source_definition
    ):
        """Test that compiled code returns empty for SourceDefinition even when enabled."""
        runner = PrefectDbtRunner(include_compiled_code=True)

        result = runner._get_compiled_code(mock_source_definition)

        assert result == ""

    def test_get_compiled_code_returns_empty_for_source_definition_when_disabled(
        self, mock_source_definition
    ):
        """Test that compiled code returns empty for SourceDefinition when disabled."""
        runner = PrefectDbtRunner(include_compiled_code=False)

        result = runner._get_compiled_code(mock_source_definition)

        assert result == ""

    def test_get_compiled_code_returns_formatted_sql_when_enabled(
        self, tmp_path: Path, mock_manifest, mock_manifest_node
    ):
        """Test that compiled code returns formatted SQL when enabled."""
        runner = PrefectDbtRunner(manifest=mock_manifest, include_compiled_code=True)
        runner._project_dir = tmp_path
        runner._target_path = Path("target")

        # Create compiled SQL file
        compiled_path = tmp_path / "target" / "compiled" / "test_project" / "models"
        compiled_path.mkdir(parents=True)
        sql_file = compiled_path / "test_model.sql"
        sql_file.write_text("SELECT * FROM test_table")

        result = runner._get_compiled_code(mock_manifest_node)

        assert "SELECT * FROM test_table" in result

    def test_get_compiled_code_returns_empty_when_file_not_found(
        self, tmp_path: Path, mock_manifest, mock_manifest_node
    ):
        """Test that compiled code returns empty when file not found."""
        runner = PrefectDbtRunner(manifest=mock_manifest, include_compiled_code=True)
        runner._project_dir = tmp_path
        runner._target_path = Path("target")

        result = runner._get_compiled_code(mock_manifest_node)

        assert result == ""

    def test_asset_description_omits_compiled_code_outside_compiled_directory(
        self, tmp_path: Path, mock_manifest, mock_manifest_node
    ):
        runner = PrefectDbtRunner(manifest=mock_manifest, include_compiled_code=True)
        runner._project_dir = tmp_path
        runner._target_path = tmp_path / "artifacts"

        outside_file = tmp_path / "external.sql"
        outside_file.write_text("SELECT 'outside the compiled directory'")
        project_compiled_dir = runner.target_path / "compiled" / "test_project"
        project_compiled_dir.mkdir(parents=True)
        (project_compiled_dir / "models").mkdir()
        (project_compiled_dir / mock_manifest_node.original_file_path).symlink_to(
            outside_file
        )

        asset = runner._create_asset_from_node(mock_manifest_node, "snowflake")

        assert asset.properties is not None
        assert asset.properties.description == mock_manifest_node.description


class TestPrefectDbtRunnerEventProcessing:
    """Test event processing functionality."""

    def test_get_dbt_event_msg_extracts_message(self, mock_event):
        """Test that event message extraction works correctly."""
        mock_event.info.msg = "Test message"

        result = PrefectDbtRunner.get_dbt_event_msg(mock_event)

        assert result == "Test message"

    def test_get_dbt_event_node_id_extracts_node_id(self, mock_event):
        """Test that node ID extraction works correctly."""
        # mock_event.data.node_info is already a Mock with .unique_id
        runner = PrefectDbtRunner()
        result = runner._get_dbt_event_node_id(mock_event)

        assert result == "model.test_project.test_model"


class TestPrefectDbtRunnerCLIArgumentHandling:
    """Test CLI argument handling functionality."""

    def test_extract_flag_value_finds_flag(self):
        """Test that flag value extraction works correctly."""
        runner = PrefectDbtRunner()
        args = ["--target-path", "/custom/path", "run"]

        result_args, result_value = runner._extract_flag_value(args, "--target-path")

        assert result_args == ["run"]
        assert result_value == "/custom/path"

    def test_extract_flag_value_handles_missing_flag(self):
        """Test that missing flag is handled correctly."""
        runner = PrefectDbtRunner()
        args = ["run"]

        result_args, result_value = runner._extract_flag_value(args, "--target-path")

        assert result_args == ["run"]
        assert result_value is None

    def test_update_setting_from_kwargs(self):
        """Test that settings are updated from kwargs."""
        runner = PrefectDbtRunner()
        kwargs = {"target_path": "/custom/path"}

        runner._update_setting_from_kwargs("target_path", kwargs)

        assert runner._target_path == "/custom/path"
        assert "target_path" not in kwargs

    def test_update_setting_from_cli_flag(self):
        """Test that settings are updated from CLI flags."""
        runner = PrefectDbtRunner()
        args = ["--target-path", "/custom/path", "run"]

        result_args = runner._update_setting_from_cli_flag(
            args, "--target-path", "target_path", Path
        )

        assert result_args == ["run"]
        assert runner._target_path == Path("/custom/path")


class TestPrefectDbtRunnerInvoke:
    """Test the main invoke method."""

    def test_invoke_successful_command(
        self, mock_dbt_runner_class, mock_settings_context_manager
    ):
        """Test successful command invocation."""
        runner = PrefectDbtRunner()
        mock_dbt_runner_class.return_value.invoke.return_value = Mock(
            success=True, result=None
        )

        result = runner.invoke(["run"])

        assert result.success is True
        mock_dbt_runner_class.assert_called_once()

    def test_invoke_emits_run_hooks(
        self, mock_dbt_runner_class, mock_settings_context_manager
    ):
        runner = PrefectDbtRunner()
        mock_dbt_runner_class.return_value.invoke.return_value = Mock(
            success=True, result=None, exception=None
        )
        seen: list[tuple[str, str | None]] = []

        @runner.on_run_start
        def before_run(ctx):
            seen.append((ctx.event, ctx.command))

        @runner.on_run_end
        def after_run(ctx):
            seen.append((ctx.event, ctx.status))

        runner.invoke(["run"])

        assert seen == [("run_start", "run"), ("run_end", "success")]

    def test_invoke_hook_failures_do_not_fail_command(
        self, mock_dbt_runner_class, mock_settings_context_manager
    ):
        runner = PrefectDbtRunner()
        mock_dbt_runner_class.return_value.invoke.return_value = Mock(
            success=True, result=None, exception=None
        )

        @runner.on_run_end
        def broken_hook(ctx):
            raise RuntimeError("boom")

        result = runner.invoke(["run"])

        assert result.success is True

    def test_invoke_with_callbacks_in_flow_context(
        self, mock_dbt_runner_class, mock_settings_context_manager
    ):
        """Test that callbacks are created when in flow context."""
        runner = PrefectDbtRunner()
        mock_dbt_runner_class.return_value.invoke.return_value = Mock(
            success=True, result=None
        )

        @flow
        def test_flow():
            return runner.invoke(["run"])

        with patch("prefect_dbt.core.runner.serialize_context") as mock_context:
            mock_context.return_value = {"flow_run_context": {"id": "test"}}
            result = test_flow()

        assert result.success is True
        # Verify callbacks were created (unified callback approach uses 1 callback)
        mock_dbt_runner_class.assert_called_once()
        call_args = mock_dbt_runner_class.call_args
        assert len(call_args.kwargs["callbacks"]) == 1

    def test_invoke_with_force_nodes_as_tasks(
        self, mock_dbt_runner_class, mock_settings_context_manager
    ):
        """Test that callbacks are created when force_nodes_as_tasks is True."""
        runner = PrefectDbtRunner(_force_nodes_as_tasks=True)
        mock_dbt_runner_class.return_value.invoke.return_value = Mock(
            success=True, result=None
        )

        with patch("prefect_dbt.core.runner.serialize_context") as mock_context:
            mock_context.return_value = {}
            result = runner.invoke(["run"])

        assert result.success is True
        # Verify callbacks were created (unified callback approach uses 1 callback)
        mock_dbt_runner_class.assert_called_once()
        call_args = mock_dbt_runner_class.call_args
        assert len(call_args.kwargs["callbacks"]) == 1

    def test_invoke_with_post_model_hook_creates_callback_without_tasks(
        self,
        mock_dbt_runner_class,
        mock_settings_context_manager,
        mock_manifest,
        mock_manifest_node,
    ):
        """Node hooks should observe dbt events outside a flow without creating tasks."""
        mock_manifest.nodes = {mock_manifest_node.unique_id: mock_manifest_node}
        runner = PrefectDbtRunner(manifest=mock_manifest)
        seen: list[tuple[str | None, str | None]] = []

        @runner.post_model
        def after_model(ctx):
            seen.append((ctx.node_id, ctx.status))

        finish_event = Mock(spec=EventMsg)
        finish_event.info = Mock()
        finish_event.info.name = "NodeFinished"
        finish_event.info.msg = "done"
        finish_event.data = Mock()
        finish_event.data.node_info = Mock()
        finish_event.data.node_info.unique_id = mock_manifest_node.unique_id

        def invoke_with_event(args):
            callbacks = mock_dbt_runner_class.call_args.kwargs["callbacks"]
            assert len(callbacks) == 1
            callbacks[0](finish_event)
            return Mock(success=True, result=None, exception=None)

        mock_dbt_runner_class.return_value.invoke.side_effect = invoke_with_event

        with (
            patch("prefect_dbt.core.runner.serialize_context", return_value={}),
            patch(
                "prefect_dbt.core.runner.MessageToDict",
                return_value={"node_info": {"node_status": "success"}},
            ),
            patch.object(runner, "_call_task") as mock_call_task,
        ):
            result = runner.invoke(["build"])

        assert result.success is True
        assert seen == [(mock_manifest_node.unique_id, "success")]
        mock_call_task.assert_not_called()

    def test_invoke_on_run_end_select_filter_survives_callback_shutdown(
        self, mock_dbt_runner_class, mock_settings_context_manager
    ):
        runner = PrefectDbtRunner()
        mock_dbt_runner_class.return_value.invoke.return_value = Mock(
            success=True, result=None, exception=None
        )
        seen: list[str | None] = []

        @runner.on_run_end(select="tag:marts")
        def after_marts(ctx):
            seen.append(ctx.status)

        with (
            patch(
                "prefect_dbt.core.runner.serialize_context",
                return_value={"flow_run_context": {"id": "test"}},
            ),
            patch.object(
                runner,
                "_build_dbt_hook_selection_cache",
                return_value={"tag:marts": {"model.test.marts"}},
            ),
            patch.object(
                runner,
                "_extract_run_artifacts",
                return_value={"model.test.marts": {"status": "success"}},
            ),
        ):
            runner.invoke(["build"])

        assert seen == ["success"]

    def test_invoke_sets_log_level_none_in_context(
        self, mock_dbt_runner_class, mock_settings_context_manager
    ):
        """Test that log level is set to none when in flow context."""
        runner = PrefectDbtRunner()
        mock_dbt_runner_class.return_value.invoke.return_value = Mock(
            success=True, result=None
        )

        @flow
        def test_flow():
            return runner.invoke(["run"])

        with patch("prefect_dbt.core.runner.serialize_context") as mock_context:
            mock_context.return_value = {"flow_run_context": {"id": "test"}}
            test_flow()

        # Verify log_level was set to "none"
        call_args = mock_dbt_runner_class.return_value.invoke.call_args
        args_list = call_args.args[0]
        assert two_consecutive_items_in_list("--log-level", "none", args_list)

    def test_invoke_uses_original_log_level_outside_context(
        self, mock_dbt_runner_class, mock_settings_context_manager
    ):
        """Test that original log level is used outside flow context."""
        runner = PrefectDbtRunner()
        mock_dbt_runner_class.return_value.invoke.return_value = Mock(
            success=True, result=None
        )

        with patch("prefect_dbt.core.runner.serialize_context") as mock_context:
            mock_context.return_value = {}
            runner.invoke(["run"])

        # Verify log_level was set to the original value
        call_args = mock_dbt_runner_class.return_value.invoke.call_args
        args_list = call_args.args[0]
        assert two_consecutive_items_in_list(
            "--log-level", str(runner.log_level.value), args_list
        )

    def test_invoke_handles_dbt_exceptions(
        self, mock_dbt_runner_class, mock_settings_context_manager
    ):
        """Test that dbt exceptions are handled correctly."""
        runner = PrefectDbtRunner()
        mock_dbt_runner_class.return_value.invoke.return_value = Mock(
            success=False, exception="dbt error"
        )

        with pytest.raises(ValueError, match="Failed to invoke dbt command"):
            runner.invoke(["run"])

    def test_invoke_handles_dbt_failures_with_raise_on_failure_true(
        self, mock_dbt_runner_class, mock_settings_context_manager
    ):
        """Test that dbt failures raise when raise_on_failure is True."""
        runner = PrefectDbtRunner(raise_on_failure=True)

        # Create a mock result with failures
        mock_result = Mock(spec=RunExecutionResult)
        mock_node = Mock()
        mock_node.resource_type = "model"
        mock_node.name = "test_model"
        mock_result.results = [
            Mock(status=RunStatus.Error, node=mock_node, message="Test error")
        ]

        mock_dbt_runner_class.return_value.invoke.return_value = Mock(
            success=False, exception=None, result=mock_result
        )

        with pytest.raises(ValueError, match="Failures detected"):
            runner.invoke(["run"])

    def test_invoke_handles_dbt_failures_with_raise_on_failure_false(
        self, mock_dbt_runner_class, mock_settings_context_manager
    ):
        """Test that dbt failures don't raise when raise_on_failure is False."""
        runner = PrefectDbtRunner(raise_on_failure=False)

        # Create a mock result with failures
        mock_result = Mock(spec=RunExecutionResult)
        mock_node = Mock()
        mock_node.resource_type = "model"
        mock_node.name = "test_model"
        mock_result.results = [
            Mock(status=RunStatus.Error, node=mock_node, message="Test error")
        ]

        mock_dbt_runner_class.return_value.invoke.return_value = Mock(
            success=False, exception=None, result=mock_result
        )

        result = runner.invoke(["run"])
        assert result.success is False

    def test_invoke_handles_kwargs_and_cli_flags_together(
        self, mock_dbt_runner_class, mock_settings_context_manager
    ):
        """Test that kwargs and CLI flags are handled together."""
        runner = PrefectDbtRunner()
        mock_dbt_runner_class.return_value.invoke.return_value = Mock(
            success=True, result=None
        )

        result = runner.invoke(
            ["--target-path", "/cli/path", "run"], target_path="/kwargs/path"
        )

        assert result.success is True
        # Verify the CLI flags take precedence (processed after kwargs)
        call_args = mock_dbt_runner_class.return_value.invoke.call_args
        args_list = call_args.args[0]
        assert two_consecutive_items_in_list(
            "--target-path", str(Path("/cli/path")), args_list
        )
        assert not two_consecutive_items_in_list(
            "--target-path", str(Path("/kwargs/path")), args_list
        )

    def test_invoke_uses_resolve_profiles_yml_context_manager(
        self, mock_dbt_runner_class, mock_settings_context_manager
    ):
        """Test that the profiles.yml context manager is used."""
        runner = PrefectDbtRunner()
        mock_dbt_runner_class.return_value.invoke.return_value = Mock(
            success=True, result=None
        )

        runner.invoke(["run"])

        mock_settings_context_manager.assert_called_once()

    def test_invoke_omits_target_path_for_deps_with_flags_before_command(
        self, mock_dbt_runner_class, mock_settings_context_manager
    ):
        """Test that target_path is not passed to deps when flags appear before command.

        Regression test for https://github.com/PrefectHQ/prefect/issues/19686

        When flags with values appear before the command (e.g., --log-format json deps),
        the command detection should correctly identify 'deps' as the command, not 'json'.
        Since 'deps' doesn't support --target-path, it should be omitted.
        """
        runner = PrefectDbtRunner()
        mock_dbt_runner_class.return_value.invoke.return_value = Mock(
            success=True, result=None
        )

        runner.invoke(
            [
                "--no-use-colors",
                "--log-format",
                "json",
                "deps",
                "--vars",
                '{"foo": "bar"}',
            ]
        )

        call_args = mock_dbt_runner_class.return_value.invoke.call_args
        args_list = call_args.args[0]
        assert "--target-path" not in args_list, (
            f"--target-path should not be passed to 'deps' command, got: {args_list}"
        )

    def test_invoke_handles_multi_word_commands(
        self, mock_dbt_runner_class, mock_settings_context_manager
    ):
        """Test that multi-word commands include all necessary parameters."""
        runner = PrefectDbtRunner()
        mock_dbt_runner_class.return_value.invoke.return_value = Mock(
            success=True, result=None
        )

        result = runner.invoke(["source", "freshness"])

        assert result.success
        mock_dbt_runner_class.assert_called_once()

        call_args = mock_dbt_runner_class.return_value.invoke.call_args
        args_list = call_args.args[0]
        assert "--profiles-dir" in args_list
        # --project-dir is accepted by `source freshness`, but not by `source`
        assert "--project-dir" in args_list


class TestPrefectDbtRunnerCallbackCreation:
    """Test callback creation functionality."""

    def test_create_logging_callback_returns_callable(self, mock_task_state):
        """Test that logging callback creation returns a callable."""
        runner = PrefectDbtRunner()
        context = {"test": "context"}

        callback = runner._create_logging_callback(
            mock_task_state, EventLevel.INFO, context
        )

        assert callable(callback)

    def test_create_node_started_callback_returns_callable(self, mock_task_state):
        """Test that node started callback creation returns a callable."""
        runner = PrefectDbtRunner()
        context = {"test": "context"}

        callback = runner._create_node_started_callback(mock_task_state, context)

        assert callable(callback)

    def test_create_node_finished_callback_returns_callable(self, mock_task_state):
        """Test that node finished callback creation returns a callable."""
        runner = PrefectDbtRunner()
        context = {"test": "context"}

        callback = runner._create_node_finished_callback(mock_task_state, context)

        assert callable(callback)

    def test_create_node_finished_callback_with_add_test_edges(self, mock_task_state):
        """Test that node finished callback works with add_test_edges."""
        runner = PrefectDbtRunner()
        context = {"test": "context"}

        callback = runner._create_node_finished_callback(
            mock_task_state, context, add_test_edges=True
        )

        assert callable(callback)

    def test_disable_assets_logic_in_node_started_callback(
        self, mock_task_state, mock_manifest_node, mock_manifest
    ):
        """Test that disable_assets logic correctly combines node config and runner setting."""
        context = {"test": "context"}

        mock_manifest.nodes = {mock_manifest_node.unique_id: mock_manifest_node}

        runner_disabled = PrefectDbtRunner(manifest=mock_manifest, disable_assets=True)
        mock_manifest_node.config.meta = {"prefect": {}}

        with patch.object(runner_disabled, "_call_task") as mock_call_task:
            callback = runner_disabled._create_node_started_callback(
                mock_task_state, context
            )

            mock_event = Mock(spec=EventMsg)
            mock_event.info = Mock()
            mock_event.info.name = "NodeStart"
            mock_event.data = Mock()
            mock_event.data.node_info = Mock()
            mock_event.data.node_info.unique_id = mock_manifest_node.unique_id

            callback(mock_event)

            # Wait for the queue to process the callback (since callbacks are now async)
            if runner_disabled._event_queue:
                runner_disabled._event_queue.join()
                runner_disabled._stop_callback_processor()

            mock_call_task.assert_called_once_with(
                mock_task_state, mock_manifest_node, context, False
            )

    def test_unified_callback_runs_node_lifecycle_hooks(
        self, mock_task_state, mock_manifest_node, mock_manifest
    ):
        mock_manifest.nodes = {mock_manifest_node.unique_id: mock_manifest_node}
        runner = PrefectDbtRunner(manifest=mock_manifest)
        context = {"test": "context"}

        with (
            patch.object(runner, "_call_task") as mock_call_task,
            patch(
                "prefect_dbt.core.runner.MessageToDict",
                return_value={"node_info": {"node_status": "success"}},
            ),
        ):
            callback = runner._create_unified_callback(
                mock_task_state, EventLevel.INFO, context
            )

            start_event = Mock(spec=EventMsg)
            start_event.info = Mock()
            start_event.info.name = "NodeStart"
            start_event.data = Mock()
            start_event.data.node_info = Mock()
            start_event.data.node_info.unique_id = mock_manifest_node.unique_id

            finish_event = Mock(spec=EventMsg)
            finish_event.info = Mock()
            finish_event.info.name = "NodeFinished"
            finish_event.info.msg = "done"
            finish_event.data = Mock()
            finish_event.data.node_info = Mock()
            finish_event.data.node_info.unique_id = mock_manifest_node.unique_id

            callback(start_event)
            callback(finish_event)

            if runner._event_queue:
                runner._event_queue.join()
                runner._stop_callback_processor()

        mock_call_task.assert_called_once_with(
            mock_task_state,
            mock_manifest_node,
            context,
            True,
        )

    def test_unified_callback_creates_task_for_source_freshness(
        self, mock_task_state, mock_source_definition, mock_manifest
    ):
        """`dbt source freshness` emits NodeStart for sources, which live in
        `manifest.sources` rather than `manifest.nodes`."""
        mock_manifest.sources = {
            mock_source_definition.unique_id: mock_source_definition
        }
        runner = PrefectDbtRunner(manifest=mock_manifest)
        context = {"test": "context"}

        with patch.object(runner, "_call_task") as mock_call_task:
            callback = runner._create_unified_callback(
                mock_task_state, EventLevel.INFO, context
            )

            start_event = Mock(spec=EventMsg)
            start_event.info = Mock()
            start_event.info.name = "NodeStart"
            start_event.data = Mock()
            start_event.data.node_info = Mock()
            start_event.data.node_info.unique_id = mock_source_definition.unique_id

            callback(start_event)

            if runner._event_queue:
                runner._event_queue.join()
                runner._stop_callback_processor()

        mock_call_task.assert_called_once_with(
            mock_task_state, mock_source_definition, context, True
        )

    def test_unified_callback_tracks_microbatch_model_as_single_node(
        self, mock_manifest_node, mock_manifest
    ):
        """dbt emits a `NodeStart`/`NodeFinished` pair for a microbatch model and
        for each of its batches, all with the model's unique_id."""
        mock_manifest.nodes = {mock_manifest_node.unique_id: mock_manifest_node}
        runner = PrefectDbtRunner(manifest=mock_manifest)
        task_state = NodeTaskTracker()
        context = {"test": "context"}
        post_model_statuses: list[str | None] = []

        @runner.post_model
        def after_model(ctx):
            post_model_statuses.append(ctx.status)

        def make_event(name: str, node_status: str | None = None) -> Mock:
            event = Mock(spec=EventMsg)
            event.info = Mock()
            event.info.name = name
            event.info.msg = f"{name} {node_status}"
            event.data = Mock()
            event.data.node_info = Mock()
            event.data.node_info.unique_id = mock_manifest_node.unique_id
            event.data.node_status = node_status
            return event

        events = [
            make_event("NodeStart"),
            make_event("NodeStart"),
            make_event("NodeFinished", "error"),
            make_event("NodeStart"),
            make_event("NodeFinished", "success"),
            make_event("NodeFinished", "success"),
        ]

        with (
            patch.object(runner, "_call_task") as mock_call_task,
            patch(
                "prefect_dbt.core.runner.MessageToDict",
                side_effect=lambda data, **kwargs: {
                    "node_info": {"node_status": data.node_status}
                },
            ),
        ):
            callback = runner._create_unified_callback(
                task_state, EventLevel.INFO, context
            )
            task_state.start_task(mock_manifest_node.unique_id, Mock())

            for event in events[:-1]:
                callback(event)
            runner._event_queue.join()

            assert not task_state.is_node_complete(mock_manifest_node.unique_id)
            assert mock_manifest_node.unique_id not in runner._skipped_nodes
            assert post_model_statuses == []

            callback(events[-1])
            runner._event_queue.join()
            runner._stop_callback_processor()

        mock_call_task.assert_called_once_with(
            task_state, mock_manifest_node, context, True
        )
        assert task_state.wait_for_node_completion(
            mock_manifest_node.unique_id, timeout=0
        )
        assert task_state.get_node_status(mock_manifest_node.unique_id) == {
            "event_data": {"node_info": {"node_status": "success"}},
            "event_message": "NodeFinished success",
        }
        assert post_model_statuses == ["success"]

    @pytest.mark.parametrize(
        "callback_factory", ["_create_unified_callback", "_create_logging_callback"]
    )
    @pytest.mark.parametrize("log_target", ["enclosing_task", "flow", "node_task"])
    def test_node_logs_preserve_run_attribution(
        self,
        mock_manifest: Mock,
        caplog: pytest.LogCaptureFixture,
        callback_factory: str,
        log_target: str,
    ):
        """Route source logs to the caller and registered model logs to their task."""
        runner = PrefectDbtRunner(manifest=mock_manifest)
        tracker = NodeTaskTracker()
        node_id = (
            "model.test_project.test_model"
            if log_target == "node_task"
            else "source.test_project.test_source"
        )
        node_task_run_id = uuid4()
        if log_target == "node_task":
            tracker.set_task_run_id(node_id, node_task_run_id)
            tracker.set_task_run_name(node_id, "dbt-model-task")

        message = "dbt node attribution regression"
        event = Mock(spec=EventMsg)
        event.info = Mock(name="event_info")
        event.info.name = "FreshnessCheckDone"
        event.info.level = EventLevel.INFO
        event.info.msg = message
        event.data = Mock()
        event.data.node_info.unique_id = node_id

        def emit_node_log() -> None:
            # Use real serialization, background processing, hydration, and loggers.
            callback = getattr(runner, callback_factory)(
                tracker, EventLevel.INFO, serialize_context()
            )
            try:
                # Mock only dbt's protobuf event conversion.
                with patch(
                    "prefect_dbt.core.runner.MessageToDict",
                    return_value={"node_info": {"unique_id": node_id}},
                ):
                    callback(event)
                    runner._event_queue.join()
            finally:
                runner._stop_callback_processor()

        @task
        def enclosing_task():
            emit_node_log()
            return get_run_context().task_run.id

        @flow
        def enclosing_flow():
            flow_run_id = get_run_context().flow_run.id
            if log_target == "flow":
                emit_node_log()
                return flow_run_id, None
            return flow_run_id, enclosing_task()

        with caplog.at_level(logging.INFO):
            flow_run_id, enclosing_task_run_id = enclosing_flow()

        records = [
            record for record in caplog.records if record.getMessage() == message
        ]
        assert len(records) == 1
        record = records[0]
        assert str(record.flow_run_id) == str(flow_run_id)
        expected_task_run_id = (
            node_task_run_id if log_target == "node_task" else enclosing_task_run_id
        )
        assert str(getattr(record, "task_run_id", None)) == str(expected_task_run_id)
        assert record.name == (
            "prefect.flow_runs" if log_target == "flow" else "prefect.task_runs"
        )


class TestPrefectDbtRunnerManifestNodeOperations:
    """Test manifest node operations."""

    def test_get_upstream_manifest_nodes_and_configs_returns_correct_structure(
        self, mock_manifest, mock_manifest_node
    ):
        """Test that upstream nodes and configs are returned correctly."""
        runner = PrefectDbtRunner(manifest=mock_manifest)

        # Mock the manifest to return upstream nodes
        upstream_node = Mock(spec=ManifestNode)
        upstream_node.unique_id = "model.test_project.upstream_model"
        upstream_node.config = Mock()
        upstream_node.config.meta = {"prefect": {}}
        upstream_node.config.materialized = "view"
        upstream_node.relation_name = '"test_db"."test_schema"."upstream_model"'
        upstream_node.resource_type = NodeType.Model
        upstream_node.depends_on_nodes = []

        mock_manifest.nodes = {"model.test_project.upstream_model": upstream_node}
        mock_manifest_node.depends_on_nodes = ["model.test_project.upstream_model"]

        result = runner._get_upstream_manifest_nodes_and_configs(mock_manifest_node)

        assert len(result) == 1
        assert result[0][0] == upstream_node
        assert result[0][1] == {}

    def test_get_upstream_manifest_nodes_and_configs_handles_missing_nodes(
        self, mock_manifest, mock_manifest_node
    ):
        """Test that missing upstream nodes are handled gracefully."""
        runner = PrefectDbtRunner(manifest=mock_manifest)
        mock_manifest.nodes = {}
        mock_manifest_node.depends_on_nodes = ["model.test_project.missing_model"]

        result = runner._get_upstream_manifest_nodes_and_configs(mock_manifest_node)

        assert result == []

    @pytest.mark.parametrize(
        "depends_on",
        [
            # 1 level
            ["model.test_project.ephemeral_staging"],
            # 2 levels
            ["model.test_project.another_ephemeral_staging"],
            # multiple paths, duplicates
            [
                "model.test_project.another_ephemeral_staging",
                "model.test_project.ephemeral_staging",
            ],
            # multiple paths, duplicates, including regular
            [
                "model.test_project.another_ephemeral_staging",
                "model.test_project.ephemeral_staging",
                "model.test_project.regular_model",
            ],
        ],
    )
    def test_get_upstream_manifest_nodes_and_configs_skips_ephemeral_models(
        self, mock_manifest, mock_manifest_node, depends_on
    ):
        """
        Ephemeral models must be transparent dependency nodes.

        For any depth and any number of paths, only real upstream models
        should be returned, without duplicates.
        """
        runner = PrefectDbtRunner(manifest=mock_manifest)

        regular_node = Mock(spec=ManifestNode)
        regular_node.unique_id = "model.test_project.regular_model"
        regular_node.config = Mock()
        regular_node.config.meta = {"prefect": {}}
        regular_node.config.materialized = "view"
        regular_node.relation_name = '"test_db"."test_schema"."regular_model"'
        regular_node.resource_type = NodeType.Model
        regular_node.depends_on_nodes = []

        ephemeral_node = Mock(spec=ManifestNode)
        ephemeral_node.unique_id = "model.test_project.ephemeral_staging"
        ephemeral_node.config = Mock()
        ephemeral_node.config.meta = {"prefect": {}}
        ephemeral_node.config.materialized = "ephemeral"
        ephemeral_node.relation_name = None  # Expected for ephemeral models
        ephemeral_node.resource_type = NodeType.Model
        ephemeral_node.depends_on_nodes = ["model.test_project.regular_model"]

        another_ephemeral_node = Mock(spec=ManifestNode)
        another_ephemeral_node.unique_id = (
            "model.test_project.another_ephemeral_staging"
        )
        another_ephemeral_node.config = Mock()
        another_ephemeral_node.config.meta = {"prefect": {}}
        another_ephemeral_node.config.materialized = "ephemeral"
        another_ephemeral_node.relation_name = None
        another_ephemeral_node.resource_type = NodeType.Model
        another_ephemeral_node.depends_on_nodes = [
            "model.test_project.ephemeral_staging"
        ]

        mock_manifest.nodes = {
            "model.test_project.another_ephemeral_staging": another_ephemeral_node,
            "model.test_project.ephemeral_staging": ephemeral_node,
            "model.test_project.regular_model": regular_node,
        }

        mock_manifest_node.depends_on_nodes = depends_on

        result = runner._get_upstream_manifest_nodes_and_configs(mock_manifest_node)

        assert len(result) == 1
        assert result[0][0].unique_id == "model.test_project.regular_model"

    def test_get_upstream_manifest_nodes_and_configs_with_source_definition(
        self, mock_manifest, mock_manifest_node, mock_source_definition
    ):
        """Test that upstream source definitions are handled correctly."""
        runner = PrefectDbtRunner(manifest=mock_manifest)

        # Set up the manifest with a source definition
        mock_manifest.sources = {
            "source.test_project.test_source": mock_source_definition
        }
        mock_manifest_node.depends_on_nodes = ["source.test_project.test_source"]

        result = runner._get_upstream_manifest_nodes_and_configs(mock_manifest_node)

        assert len(result) == 1
        assert result[0][0] == mock_source_definition
        assert result[0][1] == {}

    def test_get_upstream_manifest_nodes_and_configs_with_source_definition_and_prefect_config(
        self, mock_manifest, mock_manifest_node, mock_source_definition
    ):
        """Test that upstream source definitions with prefect config are handled correctly."""
        runner = PrefectDbtRunner(manifest=mock_manifest)

        # Set up the source definition with prefect config
        mock_source_definition.meta = {"prefect": {"enable_assets": True}}
        mock_manifest.sources = {
            "source.test_project.test_source": mock_source_definition
        }
        mock_manifest_node.depends_on_nodes = ["source.test_project.test_source"]

        result = runner._get_upstream_manifest_nodes_and_configs(mock_manifest_node)

        assert len(result) == 1
        assert result[0][0] == mock_source_definition
        assert result[0][1] == {"enable_assets": True}

    def test_get_upstream_manifest_nodes_and_configs_with_mixed_upstream_nodes(
        self, mock_manifest, mock_manifest_node, mock_source_definition
    ):
        """Test that mixed upstream nodes (models and sources) are handled correctly."""
        runner = PrefectDbtRunner(manifest=mock_manifest)

        # Create an upstream model node
        upstream_node = Mock(spec=ManifestNode)
        upstream_node.unique_id = "model.test_project.upstream_model"
        upstream_node.config = Mock()
        upstream_node.config.meta = {"prefect": {"enable_assets": False}}
        upstream_node.relation_name = '"test_db"."test_schema"."upstream_model"'
        upstream_node.resource_type = NodeType.Model
        upstream_node.depends_on_nodes = []

        # Set up the manifest with both a model and a source
        mock_manifest.nodes = {"model.test_project.upstream_model": upstream_node}
        mock_manifest.sources = {
            "source.test_project.test_source": mock_source_definition
        }
        mock_manifest_node.depends_on_nodes = [
            "model.test_project.upstream_model",
            "source.test_project.test_source",
        ]

        result = runner._get_upstream_manifest_nodes_and_configs(mock_manifest_node)

        assert len(result) == 2

        # Check that both upstream nodes are included
        upstream_unique_ids = [node[0].unique_id for node in result]
        assert "model.test_project.upstream_model" in upstream_unique_ids
        assert "source.test_project.test_source" in upstream_unique_ids

        # Check configs
        for node, config in result:
            if node.unique_id == "model.test_project.upstream_model":
                assert config == {"enable_assets": False}
            elif node.unique_id == "source.test_project.test_source":
                assert config == {}

    def test_get_upstream_manifest_nodes_and_configs_source_definition_missing_relation_name(
        self, mock_manifest, mock_manifest_node, mock_source_definition
    ):
        """Test that source definitions without relation_name are skipped."""
        runner = PrefectDbtRunner(manifest=mock_manifest)

        # Remove relation_name from source definition
        mock_source_definition.relation_name = None
        mock_manifest.sources = {
            "source.test_project.test_source": mock_source_definition
        }
        mock_manifest_node.depends_on_nodes = ["source.test_project.test_source"]

        # Should skip sources without relation_name rather than raising
        result = runner._get_upstream_manifest_nodes_and_configs(mock_manifest_node)
        assert result == []


class TestPrefectDbtRunnerTaskCreation:
    """Test task creation functionality."""

    def test_call_task_with_enable_assets_true_creates_materializing_task(
        self, mock_task_state, mock_manifest_node, mock_manifest
    ):
        """Test that materializing tasks are created when assets are enabled."""
        runner = PrefectDbtRunner(manifest=mock_manifest)
        context = {"test": "context"}

        with patch(
            "prefect_dbt.core.runner.MaterializingTask"
        ) as mock_materializing_task:
            mock_task = Mock(spec=MaterializingTask)
            mock_materializing_task.return_value = mock_task

            runner._call_task(
                mock_task_state, mock_manifest_node, context, enable_assets=True
            )

            mock_materializing_task.assert_called_once()

    def test_call_task_with_enable_assets_false_creates_regular_task(
        self, mock_task_state, mock_manifest_node, mock_manifest
    ):
        """Test that regular tasks are created when assets are disabled."""
        runner = PrefectDbtRunner(manifest=mock_manifest)
        context = {"test": "context"}

        with patch("prefect_dbt.core.runner.Task") as mock_task_class:
            mock_task = Mock(spec=Task)
            mock_task_class.return_value = mock_task

            runner._call_task(
                mock_task_state, mock_manifest_node, context, enable_assets=False
            )

            mock_task_class.assert_called_once()

    def test_call_task_for_source_creates_independent_regular_task(
        self, mock_task_state, mock_source_definition, mock_manifest
    ):
        """Sources get a plain task (no assets) and no upstream dependencies."""
        mock_source_definition.depends_on_nodes = ["model.test_project.other"]
        runner = PrefectDbtRunner(manifest=mock_manifest)

        with (
            patch("prefect_dbt.core.runner.Task") as mock_task_class,
            patch("prefect_dbt.core.runner.MaterializingTask") as mock_mat_task,
        ):
            runner._call_task(
                mock_task_state, mock_source_definition, {}, enable_assets=True
            )

        mock_task_class.assert_called_once()
        mock_mat_task.assert_not_called()
        mock_task_state.set_node_dependencies.assert_called_once_with(
            mock_source_definition.unique_id, []
        )

    def test_call_task_handles_missing_adapter_type(
        self, mock_task_state, mock_manifest_node, mock_manifest
    ):
        """Test that missing adapter type is handled gracefully."""
        runner = PrefectDbtRunner(manifest=mock_manifest)
        context = {"test": "context"}

        # Remove adapter_type from manifest metadata
        mock_manifest.metadata.adapter_type = None

        with patch("prefect_dbt.core.runner.Task") as mock_task_class:
            mock_task = Mock(spec=Task)
            mock_task_class.return_value = mock_task

            with pytest.raises(ValueError, match="Adapter type not found in manifest"):
                runner._call_task(
                    mock_task_state, mock_manifest_node, context, enable_assets=True
                )

    def test_call_task_handles_missing_relation_name_for_assets(
        self, mock_task_state, mock_manifest_node, mock_manifest
    ):
        """Test that missing relation_name creates a regular Task instead of MaterializingTask.

        Ephemeral models in dbt have relation_name=None because they're CTEs that
        don't create database objects. When enable_assets=True but relation_name is
        missing, we should fall back to creating a regular Task instead of raising
        an error.

        See: https://github.com/PrefectHQ/prefect/issues/19821
        """
        runner = PrefectDbtRunner(manifest=mock_manifest)
        context = {"test": "context"}

        # Remove relation_name from manifest node (simulates ephemeral model)
        mock_manifest_node.relation_name = None

        with patch("prefect_dbt.core.runner.Task") as mock_task_class:
            mock_task = Mock(spec=Task)
            mock_task_class.return_value = mock_task

            # Should NOT raise - should create a regular Task instead
            runner._call_task(
                mock_task_state, mock_manifest_node, context, enable_assets=True
            )

            # Verify that a regular Task was created (not MaterializingTask)
            mock_task_class.assert_called_once()

    def test_call_task_with_source_definition_upstream_nodes(
        self, mock_task_state, mock_manifest_node, mock_manifest, mock_source_definition
    ):
        """Test that tasks are created correctly with source definition upstream nodes."""
        runner = PrefectDbtRunner(manifest=mock_manifest)
        context = {"test": "context"}

        # Set up the manifest with a source definition as upstream
        mock_manifest.sources = {
            "source.test_project.test_source": mock_source_definition
        }
        mock_manifest_node.depends_on_nodes = ["source.test_project.test_source"]

        with patch(
            "prefect_dbt.core.runner.MaterializingTask"
        ) as mock_materializing_task:
            mock_task = Mock(spec=MaterializingTask)
            mock_materializing_task.return_value = mock_task

            runner._call_task(
                mock_task_state, mock_manifest_node, context, enable_assets=True
            )

            mock_materializing_task.assert_called_once()

    def test_call_task_with_mixed_upstream_nodes_including_sources(
        self, mock_task_state, mock_manifest_node, mock_manifest, mock_source_definition
    ):
        """Test that tasks are created correctly with mixed upstream nodes including sources."""
        runner = PrefectDbtRunner(manifest=mock_manifest)
        context = {"test": "context"}

        # Create an upstream model node
        upstream_node = Mock(spec=ManifestNode)
        upstream_node.unique_id = "model.test_project.upstream_model"
        upstream_node.config = Mock()
        upstream_node.config.meta = {"prefect": {"enable_assets": True}}
        upstream_node.relation_name = '"test_db"."test_schema"."upstream_model"'
        upstream_node.resource_type = NodeType.Model
        upstream_node.depends_on_nodes = []
        upstream_node.name = "upstream_model"
        upstream_node.description = "Upstream model description"

        # Set up the manifest with both a model and a source as upstream
        mock_manifest.nodes = {"model.test_project.upstream_model": upstream_node}
        mock_manifest.sources = {
            "source.test_project.test_source": mock_source_definition
        }
        mock_manifest_node.depends_on_nodes = [
            "model.test_project.upstream_model",
            "source.test_project.test_source",
        ]

        with patch(
            "prefect_dbt.core.runner.MaterializingTask"
        ) as mock_materializing_task:
            mock_task = Mock(spec=MaterializingTask)
            mock_materializing_task.return_value = mock_task

            runner._call_task(
                mock_task_state, mock_manifest_node, context, enable_assets=True
            )

            mock_materializing_task.assert_called_once()


class TestPrefectDbtRunnerBuildCommands:
    """Test build command specific functionality."""

    def test_invoke_build_command_sets_add_test_edges_true(
        self, mock_dbt_runner_class, mock_settings_context_manager
    ):
        """Test that build commands set add_test_edges to True."""
        runner = PrefectDbtRunner()
        mock_dbt_runner_class.return_value.invoke.return_value = Mock(
            success=True, result=None
        )

        with patch("prefect_dbt.core.runner.serialize_context") as mock_context:
            mock_context.return_value = {"flow_run_context": {"id": "test"}}
            runner.invoke(["build"])

        # Verify callbacks were created with add_test_edges=True (unified callback approach uses 1 callback)
        mock_dbt_runner_class.assert_called_once()
        call_args = mock_dbt_runner_class.call_args
        assert len(call_args.kwargs["callbacks"]) == 1

    def test_invoke_retry_build_command_sets_add_test_edges_true(
        self, mock_dbt_runner_class, mock_settings_context_manager, tmp_path: Path
    ):
        """Test that retry build commands set add_test_edges to True."""
        runner = PrefectDbtRunner()
        mock_dbt_runner_class.return_value.invoke.return_value = Mock(
            success=True, result=None
        )

        # Create mock run_results.json with proper schema version and elapsed_time
        results_path = tmp_path / "target" / "run_results.json"
        results_path.parent.mkdir(parents=True)
        results_data = {
            "metadata": {
                "dbt_schema_version": "https://schemas.getdbt.com/dbt/run-results/v5.json",
                "generated_at": "2023-01-01T00:00:00.000000Z",
            },
            "args": {"which": "build"},
            "results": [],
            "elapsed_time": 0.0,
        }
        with open(results_path, "w") as f:
            json.dump(results_data, f)

        runner._project_dir = tmp_path
        runner._target_path = Path("target")

        with patch("prefect_dbt.core.runner.serialize_context") as mock_context:
            mock_context.return_value = {"flow_run_context": {"id": "test"}}
            with pytest.raises(
                ValueError,
                match="Cannot retry. No previous results found at target path target",
            ):
                runner.invoke(["retry"])

    def test_invoke_retry_without_previous_results_raises_error(
        self, mock_dbt_runner_class, mock_settings_context_manager, tmp_path: Path
    ):
        """Test that retry without previous results raises an error."""
        runner = PrefectDbtRunner()
        runner._project_dir = tmp_path
        runner._target_path = Path("target")

        with pytest.raises(ValueError, match="Cannot retry. No previous results found"):
            runner.invoke(["retry"])


class TestExecuteDbtNode:
    """Test the execute_dbt_node function."""

    def test_execute_dbt_node_completes_successfully(self, mock_task_state):
        """Test that execute_dbt_node completes successfully."""
        node_id = "model.test_project.test_model"
        asset_id = "test_asset"

        # Mock successful completion
        mock_task_state.get_node_status.return_value = {
            "event_data": {"node_info": {"node_status": "success"}}
        }

        execute_dbt_node(mock_task_state, node_id, asset_id)

        mock_task_state.wait_for_node_completion.assert_called_once_with(node_id)
        mock_task_state.get_node_status.assert_called_once_with(node_id)

    @pytest.mark.parametrize(
        "node_status",
        [
            "error",
            pytest.param(
                "partial success",
                marks=pytest.mark.skipif(
                    not hasattr(NodeStatus, "PartialSuccess"),
                    reason="partial success requires dbt>=1.9",
                ),
            ),
        ],
    )
    def test_execute_dbt_node_handles_failure_status(
        self, mock_task_state, node_status
    ):
        """Test that execute_dbt_node handles failure status."""
        node_id = "model.test_project.test_model"
        asset_id = "test_asset"

        # Mock failure status
        mock_task_state.get_node_status.return_value = {
            "event_data": {"node_info": {"node_status": node_status}}
        }

        with pytest.raises(
            Exception, match=f"Node .* finished with status {node_status}"
        ):
            execute_dbt_node(mock_task_state, node_id, asset_id)

    def test_execute_dbt_node_handles_no_status(self, mock_task_state):
        """Test that execute_dbt_node handles missing status."""
        node_id = "model.test_project.test_model"
        asset_id = "test_asset"

        # Mock no status
        mock_task_state.get_node_status.return_value = None

        execute_dbt_node(mock_task_state, node_id, asset_id)

        # Should complete without error when no status is available
        mock_task_state.wait_for_node_completion.assert_called_once_with(node_id)

    @pytest.mark.parametrize("skipped_status", ["skipped"])
    def test_execute_dbt_node_raises_on_skipped_status(
        self, mock_task_state, skipped_status
    ):
        """Test that execute_dbt_node raises when a node is skipped.

        Nodes can be skipped when an upstream node fails (e.g. a pre-hook
        error in strict static analysis mode where dbt emits NodeStart before
        the upstream Run phase completes).  Without this check, the task
        function would return normally and Prefect would record the task as
        successful even though nothing ran.
        """
        node_id = "model.test_project.test_model"
        asset_id = "test_asset"

        mock_task_state.get_node_status.return_value = {
            "event_data": {"node_info": {"node_status": skipped_status}}
        }

        with pytest.raises(Exception, match="Node .* was skipped"):
            execute_dbt_node(mock_task_state, node_id, asset_id)

    def test_execute_dbt_node_with_asset_context(self, mock_task_state):
        """Test that execute_dbt_node works with asset context."""
        node_id = "model.test_project.test_model"
        asset_id = "test_asset"

        # Mock successful completion with node info
        mock_task_state.get_node_status.return_value = {
            "event_data": {"node_info": {"node_status": "success", "test_info": "test"}}
        }

        # Test without asset context (should not raise error)
        execute_dbt_node(mock_task_state, node_id, asset_id)

        # Verify the function completed successfully
        mock_task_state.wait_for_node_completion.assert_called_once_with(node_id)


class TestPrefectDbtRunnerHooks:
    def test_post_model_hook_emits_for_model_nodes(
        self, mock_manifest, mock_manifest_node
    ):
        runner = PrefectDbtRunner(manifest=mock_manifest)
        mock_manifest.nodes = {mock_manifest_node.unique_id: mock_manifest_node}
        runner._active_hook_command = "build"
        runner._active_hook_args = ("build",)
        seen: list[tuple[str | None, str | None]] = []

        @runner.post_model
        def on_model(ctx):
            seen.append((ctx.node_id, ctx.status))

        runner._run_post_model_hooks(
            mock_manifest_node.unique_id,
            {"node_info": {"node_status": "success"}},
            "ok",
        )

        assert seen == [(mock_manifest_node.unique_id, "success")]

    def test_post_model_hook_respects_select_filter(
        self, mock_manifest, mock_manifest_node
    ):
        runner = PrefectDbtRunner(manifest=mock_manifest)
        mock_manifest.nodes = {mock_manifest_node.unique_id: mock_manifest_node}
        runner._active_hook_command = "build"
        runner._active_hook_selection_cache = {
            "tag:critical": {mock_manifest_node.unique_id}
        }
        fired: list[str] = []

        @runner.post_model(select="tag:critical")
        def on_model(ctx):
            fired.append(ctx.node_id or "")

        runner._run_post_model_hooks(
            mock_manifest_node.unique_id,
            {"node_info": {"node_status": "success"}},
            "ok",
        )

        assert fired == [mock_manifest_node.unique_id]

    def test_post_model_hook_skips_non_matching_select_filter(
        self, mock_manifest, mock_manifest_node
    ):
        runner = PrefectDbtRunner(manifest=mock_manifest)
        mock_manifest.nodes = {mock_manifest_node.unique_id: mock_manifest_node}
        runner._active_hook_command = "build"
        runner._active_hook_selection_cache = {"tag:critical": set()}
        fired: list[str] = []

        @runner.post_model(select="tag:critical")
        def on_model(ctx):
            fired.append(ctx.node_id or "")

        runner._run_post_model_hooks(
            mock_manifest_node.unique_id,
            {"node_info": {"node_status": "success"}},
            "ok",
        )

        assert fired == []


class TestPrefectDbtRunnerAssetCreation:
    """Test asset creation functionality."""

    def test_create_asset_from_node_creates_asset(self, mock_manifest_node):
        """Test that assets are created correctly from manifest nodes."""
        runner = PrefectDbtRunner()
        adapter_type = "snowflake"

        with patch("prefect_dbt.core.runner.Asset") as mock_asset_class:
            mock_asset = Mock(spec=Asset)
            mock_asset_class.return_value = mock_asset

            result = runner._create_asset_from_node(mock_manifest_node, adapter_type)

            assert result == mock_asset
            mock_asset_class.assert_called_once()

    def test_create_asset_from_node_with_none_description_omits_description(
        self, mock_manifest_node
    ):
        runner = PrefectDbtRunner()
        adapter_type = "snowflake"
        mock_manifest_node.description = None

        with patch.object(runner, "_get_compiled_code", return_value=""):
            asset = runner._create_asset_from_node(mock_manifest_node, adapter_type)

        assert asset.properties is not None
        assert "description" not in asset.properties.model_dump(exclude_unset=True)

    def test_create_asset_from_node_uses_relation_name_for_display_name(
        self, mock_manifest_node
    ):
        """Test that the asset display name is derived from relation_name, not node name."""
        runner = PrefectDbtRunner()
        adapter_type = "snowflake"

        # Set up a node where name differs from the alias in relation_name
        mock_manifest_node.name = "0160_dii_material"
        mock_manifest_node.relation_name = '"MY_DB"."MY_SCHEMA"."MATERIAL"'

        asset = runner._create_asset_from_node(mock_manifest_node, adapter_type)

        assert asset.properties.name == "MY_DB.MY_SCHEMA.MATERIAL"

    def test_create_asset_from_source_definition_creates_asset(
        self, mock_source_definition
    ):
        """Test that assets are created correctly from source definitions."""
        runner = PrefectDbtRunner()
        adapter_type = "snowflake"

        with patch("prefect_dbt.core.runner.Asset") as mock_asset_class:
            mock_asset = Mock(spec=Asset)
            mock_asset_class.return_value = mock_asset

            result = runner._create_asset_from_node(
                mock_source_definition, adapter_type
            )

            assert result == mock_asset
            mock_asset_class.assert_called_once()

    def test_create_asset_from_source_definition_with_owner(
        self, mock_source_definition
    ):
        """Test that assets are created correctly from source definitions with owner."""
        runner = PrefectDbtRunner()
        adapter_type = "snowflake"
        mock_source_definition.meta = {"owner": "test_owner"}

        with patch("prefect_dbt.core.runner.Asset") as mock_asset_class:
            mock_asset = Mock(spec=Asset)
            mock_asset_class.return_value = mock_asset

            result = runner._create_asset_from_node(
                mock_source_definition, adapter_type
            )

            assert result == mock_asset
            mock_asset_class.assert_called_once()

    def test_create_asset_from_source_definition_without_owner(
        self, mock_source_definition
    ):
        """Test that assets are created correctly from source definitions without owner."""
        runner = PrefectDbtRunner()
        adapter_type = "snowflake"
        mock_source_definition.meta = {}

        with patch("prefect_dbt.core.runner.Asset") as mock_asset_class:
            mock_asset = Mock(spec=Asset)
            mock_asset_class.return_value = mock_asset

            result = runner._create_asset_from_node(
                mock_source_definition, adapter_type
            )

            assert result == mock_asset
            mock_asset_class.assert_called_once()

    def test_create_asset_from_source_definition_with_non_string_owner(
        self, mock_source_definition
    ):
        """Test that assets are created correctly from source definitions with non-string owner."""
        runner = PrefectDbtRunner()
        adapter_type = "snowflake"
        mock_source_definition.meta = {"owner": 123}  # Non-string owner

        with patch("prefect_dbt.core.runner.Asset") as mock_asset_class:
            mock_asset = Mock(spec=Asset)
            mock_asset_class.return_value = mock_asset

            result = runner._create_asset_from_node(
                mock_source_definition, adapter_type
            )

            assert result == mock_asset
            mock_asset_class.assert_called_once()

    def test_create_asset_from_node_truncates_long_combined_description(
        self, mock_manifest_node
    ):
        """Test that descriptions exceeding MAX_ASSET_DESCRIPTION_LENGTH are truncated.

        Regression test for https://github.com/PrefectHQ/prefect/issues/20748
        """
        runner = PrefectDbtRunner()
        adapter_type = "snowflake"

        # Set a base description that is short, but compiled code pushes total over limit
        mock_manifest_node.description = "Short base description"
        long_compiled = "X" * (MAX_ASSET_DESCRIPTION_LENGTH + 100)

        with patch.object(runner, "_get_compiled_code", return_value=long_compiled):
            asset = runner._create_asset_from_node(mock_manifest_node, adapter_type)

        assert asset.properties is not None
        assert asset.properties.description is not None
        assert len(asset.properties.description) <= MAX_ASSET_DESCRIPTION_LENGTH
        # Should fall back to just the base description (no compiled code)
        assert asset.properties.description == "Short base description"

    def test_create_asset_from_node_truncates_long_base_description_with_indicator(
        self, mock_manifest_node
    ):
        """Test that a base description exceeding the limit is truncated with '...' indicator."""
        runner = PrefectDbtRunner()
        adapter_type = "snowflake"

        long_base = "A" * (MAX_ASSET_DESCRIPTION_LENGTH + 500)
        mock_manifest_node.description = long_base

        with patch.object(runner, "_get_compiled_code", return_value=""):
            asset = runner._create_asset_from_node(mock_manifest_node, adapter_type)

        assert asset.properties is not None
        assert asset.properties.description is not None
        assert len(asset.properties.description) <= MAX_ASSET_DESCRIPTION_LENGTH
        assert asset.properties.description.endswith("...")

    def test_create_asset_from_node_with_missing_relation_name_raises_error(
        self, mock_manifest_node
    ):
        """Test that missing relation_name raises an error when creating assets."""
        runner = PrefectDbtRunner()
        adapter_type = "snowflake"
        mock_manifest_node.relation_name = None

        with pytest.raises(ValueError, match="Relation name not found in manifest"):
            runner._create_asset_from_node(mock_manifest_node, adapter_type)

    def test_create_asset_from_source_definition_with_missing_relation_name_raises_error(
        self, mock_source_definition
    ):
        """Test that missing relation_name raises an error when creating assets from source definitions."""
        runner = PrefectDbtRunner()
        adapter_type = "snowflake"
        mock_source_definition.relation_name = None

        with pytest.raises(ValueError, match="Relation name not found in manifest"):
            runner._create_asset_from_node(mock_source_definition, adapter_type)

    def test_create_task_options_creates_options(self, mock_manifest_node):
        """Test that task options are created correctly."""
        runner = PrefectDbtRunner()
        upstream_assets = [Mock(spec=Asset)]

        with patch("prefect_dbt.core.runner.TaskOptions") as mock_options_class:
            mock_options = Mock()
            mock_options_class.return_value = mock_options

            result = runner._create_task_options(mock_manifest_node, upstream_assets)

            assert result == mock_options
            mock_options_class.assert_called_once()


class TestPrefectDbtRunnerManifestNodeLookup:
    """Test manifest node lookup functionality."""

    def test_get_manifest_node_and_config_returns_node_and_config(
        self, mock_manifest, mock_manifest_node
    ):
        """Test that manifest node and config are returned correctly."""
        runner = PrefectDbtRunner(manifest=mock_manifest)
        node_id = "model.test_project.test_model"

        mock_manifest.nodes = {node_id: mock_manifest_node}

        result_node, result_config = runner._get_manifest_node_and_config(node_id)

        assert result_node == mock_manifest_node
        assert result_config == {}

    def test_get_manifest_node_and_config_returns_none_for_missing_node(
        self, mock_manifest
    ):
        """Test that None is returned for missing nodes."""
        runner = PrefectDbtRunner(manifest=mock_manifest)
        node_id = "model.test_project.missing_model"

        mock_manifest.nodes = {}
        mock_manifest.unit_tests = {}

        result_node, result_config = runner._get_manifest_node_and_config(node_id)

        assert result_node is None
        assert result_config == {}

    @pytest.mark.skipif(
        UnitTestDefinition is None, reason="UnitTestDefinition requires dbt-core 1.8+"
    )
    def test_get_manifest_node_and_config_returns_unit_test_node(self, mock_manifest):
        """Test that unit test nodes are found in manifest.unit_tests."""
        runner = PrefectDbtRunner(manifest=mock_manifest)
        node_id = "unit_test.test_project.test_my_model"

        unit_test_node = Mock(spec=UnitTestDefinition)
        unit_test_node.unique_id = node_id
        unit_test_node.name = "test_my_model"
        unit_test_node.resource_type = NodeType.Unit
        unit_test_node.config = Mock()
        unit_test_node.config.meta = {"prefect": {"enable_assets": False}}

        mock_manifest.nodes = {}
        mock_manifest.unit_tests = {node_id: unit_test_node}

        result_node, result_config = runner._get_manifest_node_and_config(node_id)

        assert result_node == unit_test_node
        assert result_config == {"enable_assets": False}

    @pytest.mark.skipif(
        UnitTestDefinition is None, reason="UnitTestDefinition requires dbt-core 1.8+"
    )
    def test_get_manifest_node_and_config_prefers_nodes_over_unit_tests(
        self, mock_manifest, mock_manifest_node
    ):
        """Test that manifest.nodes is checked before manifest.unit_tests."""
        runner = PrefectDbtRunner(manifest=mock_manifest)
        node_id = "model.test_project.test_model"

        unit_test_node = Mock(spec=UnitTestDefinition)
        unit_test_node.config = Mock()
        unit_test_node.config.meta = {}

        mock_manifest.nodes = {node_id: mock_manifest_node}
        mock_manifest.unit_tests = {node_id: unit_test_node}

        result_node, _ = runner._get_manifest_node_and_config(node_id)

        assert result_node == mock_manifest_node


@pytest.mark.skipif(
    UnitTestDefinition is None, reason="UnitTestDefinition requires dbt-core 1.8+"
)
class TestPrefectDbtRunnerUnitTestSupport:
    """Test unit test (dbt-core 1.8+) support in PrefectDbtRunner."""

    @pytest.fixture
    def mock_unit_test_node(self):
        """Create a mock dbt unit test definition."""
        node = Mock(spec=UnitTestDefinition)
        node.unique_id = "unit_test.test_project.test_my_model"
        node.name = "test_my_model"
        node.resource_type = NodeType.Unit
        node.original_file_path = "models/test_my_model.yml"
        node.config = Mock()
        node.config.meta = {}
        node.depends_on_nodes = []
        node.description = "Unit test for my_model"
        # UnitTestDefinition does not have relation_name or config.materialized
        del node.config.materialized
        del node.relation_name
        return node

    def test_create_task_options_for_unit_test(self, mock_unit_test_node):
        """Test that TaskOptions are created correctly for unit test nodes."""
        runner = PrefectDbtRunner()

        result = runner._create_task_options(mock_unit_test_node)

        assert result["task_run_name"] == "unit_test test_my_model"

    def test_call_task_creates_regular_task_for_unit_test(
        self, mock_task_state, mock_unit_test_node, mock_manifest
    ):
        """Test that unit test nodes create regular Tasks (not MaterializingTasks)."""
        runner = PrefectDbtRunner(manifest=mock_manifest)
        mock_manifest.unit_tests = {mock_unit_test_node.unique_id: mock_unit_test_node}
        context = {"test": "context"}

        with patch("prefect_dbt.core.runner.Task") as mock_task_class:
            mock_task = Mock(spec=Task)
            mock_task_class.return_value = mock_task

            runner._call_task(
                mock_task_state, mock_unit_test_node, context, enable_assets=True
            )

            mock_task_class.assert_called_once()

    def test_unified_callback_does_not_skip_unit_test_as_ephemeral(
        self, mock_manifest, mock_unit_test_node, mock_task_state
    ):
        """Test that unit tests are not incorrectly skipped as ephemeral nodes.

        UnitTestDefinition does not have config.materialized. The ephemeral
        check must be guarded with isinstance(manifest_node, ManifestNode).
        """
        runner = PrefectDbtRunner(manifest=mock_manifest)
        mock_manifest.nodes = {}
        mock_manifest.unit_tests = {mock_unit_test_node.unique_id: mock_unit_test_node}

        context = {"flow_run_context": {"flow_run": Mock(), "flow": Mock()}}
        callback = runner._create_unified_callback(
            task_state=mock_task_state,
            log_level=EventLevel.INFO,
            context=context,
            create_tasks_for_nodes=True,
        )

        event = Mock(spec=EventMsg)
        event.info = Mock()
        event.info.name = "NodeStart"
        event.data = Mock()
        event.data.node_info = Mock()
        event.data.node_info.unique_id = mock_unit_test_node.unique_id

        callback(event)

        # Wait for the background processor to handle the event
        time.sleep(0.5)

        runner._stop_callback_processor()

        assert mock_unit_test_node.unique_id not in runner._skipped_nodes


class TestPrefectDbtRunnerCallbackProcessorReset:
    """Test that callback processor state is properly reset between invoke() calls.

    Regression tests for https://github.com/PrefectHQ/prefect/pull/19601
    """

    def test_shutdown_waits_for_active_callback_before_reset(self, monkeypatch, caplog):
        monkeypatch.setattr(
            "prefect_dbt.core.runner._CALLBACK_SHUTDOWN_WARNING_INTERVAL", 0.5
        )
        runner = PrefectDbtRunner()
        entered = threading.Event()
        release = threading.Event()
        stopped = threading.Event()

        def callback(event):
            entered.set()
            release.wait()

        def stop():
            runner._stop_callback_processor()
            stopped.set()

        runner._start_callback_processor()
        worker = runner._callback_thread
        shutdown = runner._shutdown_event
        runner._queue_callback(callback, Mock(), priority=0)
        stopper = threading.Thread(target=stop)
        try:
            assert entered.wait(5)
            stopper.start()
            assert shutdown.wait(5)
            # The old five-second join returned while the callback still owned
            # the queue, allowing a retry to replace it beneath the worker.
            assert not stopped.wait(5.2)
            assert runner._callback_thread is worker
        finally:
            release.set()
            if stopper.ident is not None:
                stopper.join(5)
            worker.join(5)
        assert "Still waiting for the active dbt callback to finish" in caplog.text
        assert stopped.is_set()
        assert not worker.is_alive()
        assert runner._event_queue is None

        processed = threading.Event()
        runner._start_callback_processor()
        try:
            runner._queue_callback(lambda event: processed.set(), Mock(), priority=0)
            assert processed.wait(5)
            runner._event_queue.join()
        finally:
            runner._stop_callback_processor()

    def test_stop_callback_processor_resets_state(self):
        """Test that _stop_callback_processor resets all instance variables."""
        import queue
        import threading

        runner = PrefectDbtRunner()

        # Simulate state that would exist after an invoke() call
        runner._event_queue = queue.PriorityQueue()
        runner._callback_thread = threading.Thread(target=lambda: None)
        runner._shutdown_event = threading.Event()
        runner._queue_counter = 42
        runner._skipped_nodes = {"node1", "node2"}
        runner._started_nodes = {"node3", "node4"}
        runner._open_node_starts = {"node5": 2}

        # Stop should reset all state
        runner._stop_callback_processor()

        assert runner._event_queue is None
        assert runner._callback_thread is None
        assert runner._shutdown_event is None
        assert runner._queue_counter == 0
        assert runner._skipped_nodes == set()
        assert runner._started_nodes == set()
        assert runner._open_node_starts == {}

    def test_multiple_invokes_create_fresh_callback_processors(
        self, mock_dbt_runner_class, mock_settings_context_manager
    ):
        """Test that multiple invoke() calls create fresh callback processors.

        This is a regression test for a bug where the second invoke() would
        hang because it tried to use the dead queue/thread from the first invoke().
        """
        runner = PrefectDbtRunner()
        mock_dbt_runner_class.return_value.invoke.return_value = Mock(
            success=True, result=None
        )

        @flow
        def test_flow():
            # First invoke
            result1 = runner.invoke(["run"])

            # After first invoke, state should be reset
            assert runner._event_queue is None
            assert runner._callback_thread is None
            assert runner._shutdown_event is None

            # Second invoke should work (not hang)
            result2 = runner.invoke(["run"])

            return result1, result2

        with patch("prefect_dbt.core.runner.serialize_context") as mock_context:
            mock_context.return_value = {"flow_run_context": {"id": "test"}}
            result1, result2 = test_flow()

        assert result1.success is True
        assert result2.success is True
        # Verify invoke was called twice
        assert mock_dbt_runner_class.return_value.invoke.call_count == 2


class TestPrefectDbtRunnerCallbackWorkerResilience:
    """Test that the callback worker thread survives exceptions from callbacks.

    Regression tests for https://github.com/PrefectHQ/prefect/issues/20748
    """

    def test_callback_worker_continues_after_callback_exception(self):
        """Test that _callback_worker logs and continues when a callback raises."""
        import queue
        import threading

        runner = PrefectDbtRunner()
        runner._event_queue = queue.PriorityQueue()
        runner._shutdown_event = threading.Event()

        results: list[str] = []

        def good_callback(event: object) -> None:
            results.append("processed")

        def bad_callback(event: object) -> None:
            raise ValueError("simulated callback failure")

        # Queue: bad callback, then good callback, then sentinel
        runner._event_queue.put((0, 0, (bad_callback, "event1")))
        runner._event_queue.put((0, 1, (good_callback, "event2")))
        runner._event_queue.put((0, 2, None))  # sentinel

        runner._callback_worker()

        # Worker should have survived the bad callback and processed the good one
        assert results == ["processed"]
        # All items should have been marked done (queue should be fully drained)
        assert runner._event_queue.unfinished_tasks == 0


class TestPrefectDbtRunnerCancellation:
    """Regression tests for https://github.com/PrefectHQ/prefect/issues/23161"""

    def test_cancelled_error_in_result_is_reraised_not_wrapped(
        self, mock_dbt_runner_class, mock_settings_context_manager
    ):
        from prefect._internal.concurrency.cancellation import CancelledError

        runner = PrefectDbtRunner()
        mock_dbt_runner_class.return_value.invoke.return_value = Mock(
            success=False, exception=CancelledError()
        )

        with pytest.raises(CancelledError):
            runner.invoke(["run"])

    def test_task_timeout_shuts_down_dbt_and_resets_runner_state(
        self, mock_dbt_runner_class, mock_settings_context_manager
    ):
        import threading

        from prefect_dbt.core import _invoke

        from prefect.states import StateType

        invoke_finished = threading.Event()

        def _blocking_invoke(args):
            try:
                while True:
                    time.sleep(0.01)
            except KeyboardInterrupt as exc:
                return Mock(success=False, exception=exc)
            finally:
                invoke_finished.set()

        mock_dbt_runner_class.return_value.invoke.side_effect = _blocking_invoke
        runner = PrefectDbtRunner()

        @runner.on_run_start
        def _hook(ctx):
            pass

        @task(timeout_seconds=0.5)
        def run_dbt():
            runner.invoke(["run"])

        with (
            patch.object(runner, "_build_dbt_hook_selection_cache", return_value={}),
            patch.dict(_invoke.FACTORY.adapters, {}, clear=True),
        ):
            state = run_dbt(return_state=True)

        assert state.name == "TimedOut"
        assert state.type == StateType.FAILED
        assert invoke_finished.is_set()
        assert runner._event_queue is None
        assert runner._callback_thread is None
        assert runner._active_hook_command == ""
        assert runner._active_hook_args == ()
        assert runner._active_hook_selection_cache == {}
        assert not any(t.name == "prefect-dbt-invoke" for t in threading.enumerate())

    def test_task_timeout_fails_started_node_tasks(
        self, mock_dbt_runner_class, mock_settings_context_manager
    ):
        """A node task created from `NodeStart` must not wait forever for a
        `NodeFinished` that dbt never emits after being cancelled."""
        import threading

        from prefect_dbt.core import _invoke
        from prefect_dbt.core._tracker import NodeTaskTracker

        trackers: list[NodeTaskTracker] = []
        original_init = NodeTaskTracker.__init__

        def _capturing_init(self):
            original_init(self)
            trackers.append(self)

        def _blocking_invoke(args):
            try:
                while True:
                    time.sleep(0.01)
            except KeyboardInterrupt as exc:
                return Mock(success=False, exception=exc)

        mock_dbt_runner_class.return_value.invoke.side_effect = _blocking_invoke
        runner = PrefectDbtRunner()
        node_waiter_done = threading.Event()

        @task(timeout_seconds=0.5)
        def run_dbt():
            runner.invoke(["run"])

        with (
            patch.object(NodeTaskTracker, "__init__", _capturing_init),
            patch.dict(_invoke.FACTORY.adapters, {}, clear=True),
        ):
            # Simulate a NodeStart having been processed: a task thread is
            # blocked in execute_dbt_node waiting for the node to finish.
            def _start_node_when_tracker_exists():
                while not trackers:
                    time.sleep(0.01)
                tracker = trackers[0]
                tracker.start_task("model.a", Mock())

                def _wait():
                    try:
                        execute_dbt_node(tracker, "model.a", None)
                    except Exception:
                        pass
                    node_waiter_done.set()

                waiter = threading.Thread(target=_wait, daemon=True)
                tracker._task_threads.append(waiter)
                waiter.start()

            threading.Thread(
                target=_start_node_when_tracker_exists, daemon=True
            ).start()
            state = run_dbt(return_state=True)

        assert state.name == "TimedOut"
        assert node_waiter_done.is_set()
        status = trackers[0].get_node_status("model.a")
        assert status["event_data"]["node_info"]["node_status"] == "error"


def test_returned_cancellation_finishes_incomplete_nodes(
    mock_dbt_runner_class,
    mock_settings_context_manager,
):
    tracker = NodeTaskTracker()
    tracker.start_task("model.a", Mock())
    finished = threading.Event()

    def wait_for_node():
        tracker.wait_for_node_completion("model.a")
        finished.set()

    waiter = threading.Thread(target=wait_for_node, daemon=True)
    tracker._task_threads.append(waiter)
    waiter.start()
    error = CancelledError()
    mock_dbt_runner_class.return_value.invoke.return_value = Mock(
        success=False,
        exception=error,
    )
    try:
        with patch("prefect_dbt.core.runner.NodeTaskTracker", return_value=tracker):
            with pytest.raises(CancelledError) as raised:
                PrefectDbtRunner().invoke(["run"])
        assert raised.value is error
        assert finished.wait(1)
        assert (
            tracker.get_node_status("model.a")["event_data"]["node_info"]["node_status"]
            == "error"
        )
    finally:
        tracker.fail_incomplete_nodes("test cleanup")
        waiter.join(5)
