"""
Data structures and parser for dbt manifest.json files.

This module provides:
- DbtNode: Immutable representation of a dbt node
- ExecutionWave: A group of nodes that can execute in parallel
- ManifestParser: Parser for dbt manifest.json with dependency resolution
- resolve_selection: Resolve dbt selectors to node IDs via `dbt ls`
- DbtLsError: Exception raised when `dbt ls` fails
"""

import json
import logging
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from dbt.cli.main import dbtRunner
from dbt.node_types import NodeType

try:
    from dbt_common.events.base_types import EventLevel, EventMsg
except ImportError:
    from dbt.events.base_types import EventLevel, EventMsg  # type: ignore[no-redef]

logger = logging.getLogger(__name__)

# dbt event levels that should always be re-emitted via Python logging even
# when dbt's console logger is silenced. These surface user-actionable
# signals like "selection criterion does not match any enabled nodes".
_SURFACED_EVENT_LEVELS: frozenset[EventLevel] = frozenset(
    {EventLevel.WARN, EventLevel.ERROR}
)

# Resource types that are test-like (schema/data tests and unit tests).
# NodeType.Unit was added in dbt-core 1.8; guard for older versions.
_TEST_TYPES = frozenset(
    t for t in (NodeType.Test, getattr(NodeType, "Unit", None)) if t is not None
)


def _parse_node_type(resource_type: str) -> NodeType:
    """Parse a dbt node type, defaulting unknown values to model."""
    try:
        return NodeType(resource_type)
    except ValueError:
        return NodeType.Model


def _create_node_from_manifest_data(
    unique_id: str,
    node_data: dict[str, Any],
    resource_type: NodeType,
) -> "DbtNode":
    depends_on_data = node_data.get("depends_on", {})
    config = node_data.get("config", {})

    return DbtNode(
        unique_id=unique_id,
        name=node_data.get("name", ""),
        resource_type=resource_type,
        depends_on=tuple(depends_on_data.get("nodes", [])),
        depends_on_macros=tuple(depends_on_data.get("macros", [])),
        fqn=tuple(node_data.get("fqn", [])),
        materialization=config.get("materialized"),
        relation_name=node_data.get("relation_name"),
        original_file_path=node_data.get("original_file_path"),
        config=config,
        description=node_data.get("description"),
        compiled_code=node_data.get("compiled_code"),
    )


@dataclass(frozen=True)
class DbtNode:
    """Immutable representation of a dbt node from manifest.json.

    Attributes:
        unique_id: Full dbt identifier (e.g., "model.analytics.stg_users")
        name: Short name (e.g., "stg_users")
        resource_type: Node type from dbt (Model, Source, Test, etc.)
        depends_on: Tuple of unique_ids this node depends on (tuple for hashability)
        depends_on_macros: Tuple of macro unique_ids this node depends on
        fqn: Fully-qualified name as a tuple of path segments
        materialization: How the node is materialized ("view", "table", "ephemeral", etc.)
        relation_name: Database relation name
        original_file_path: Path to the source SQL/YAML file
        config: Node configuration dictionary
        description: Optional node description from the dbt project
        compiled_code: Compiled SQL code (populated by `dbt compile`)
    """

    unique_id: str
    name: str
    resource_type: NodeType
    depends_on: tuple[str, ...] = field(default_factory=tuple)
    depends_on_macros: tuple[str, ...] = field(default_factory=tuple)
    fqn: tuple[str, ...] = field(default_factory=tuple)
    materialization: str | None = None
    relation_name: str | None = None
    original_file_path: str | None = None
    config: dict[str, Any] = field(default_factory=dict)
    description: str | None = None
    compiled_code: str | None = None

    # Resource types that produce database objects via `dbt run`/`dbt seed`/`dbt snapshot`.
    # Tests are excluded because they use `dbt test` and have their own scheduling strategy.
    _RUNNABLE_TYPES = frozenset({NodeType.Model, NodeType.Seed, NodeType.Snapshot})

    @property
    def is_executable(self) -> bool:
        """Return True only for runnable, non-ephemeral nodes.

        Returns False for:
        - Sources (external tables, not executed)
        - Tests (executed separately via `dbt test`)
        - Ephemeral models (compiled inline, no database object)
        - Exposures, analyses, and other non-run resource types
        """
        if self.resource_type not in self._RUNNABLE_TYPES:
            return False
        if self.materialization == "ephemeral":
            return False
        return True

    @property
    def dbt_selector(self) -> str:
        """Return a precise dbt selector string for this node.

        For runnable resource types (models, seeds, snapshots) each node
        has a dedicated file, so `path:<original_file_path>` is both
        globally unique and selects exactly one node.

        Tests are excluded from `path:` selection because multiple test
        nodes can be defined in a single YAML schema file — using
        `path:` would over-select.

        Falls back to dot-joined FQN, then bare node name.
        """
        if self.original_file_path and self.resource_type in self._RUNNABLE_TYPES:
            return f"path:{self.original_file_path}"
        if self.fqn:
            return ".".join(self.fqn)
        return self.name

    def __hash__(self) -> int:
        return hash(self.unique_id)


def create_dbt_node_from_manifest_data(
    unique_id: str, node_data: dict[str, Any]
) -> DbtNode:
    """Create a `DbtNode` from manifest node data."""
    return _create_node_from_manifest_data(
        unique_id,
        node_data,
        _parse_node_type(node_data.get("resource_type", "model")),
    )


def create_dbt_source_node_from_manifest_data(
    unique_id: str, source_data: dict[str, Any]
) -> DbtNode:
    """Create a `DbtNode` from manifest source data."""
    return _create_node_from_manifest_data(unique_id, source_data, NodeType.Source)


@dataclass
class ExecutionWave:
    """A group of nodes that can be executed in parallel.

    All nodes in a wave have their dependencies satisfied by previous waves.

    Attributes:
        wave_number: Zero-indexed wave number (0 = first wave, no dependencies)
        nodes: List of DbtNode objects that can execute concurrently
    """

    wave_number: int
    nodes: list[DbtNode] = field(default_factory=list)


class ManifestParser:
    """Parser for dbt manifest.json files with dependency resolution.

    This parser:
    - Reads manifest.json directly (not using dbt's Manifest class)
    - Excludes ephemeral models and sources from executable nodes
    - Resolves transitive dependencies through ephemeral models
    - Computes execution waves using Kahn's algorithm

    Example:
        parser = ManifestParser(Path("target/manifest.json"))
        waves = parser.compute_execution_waves()
        for wave in waves:
            print(f"Wave {wave.wave_number}: {[n.name for n in wave.nodes]}")
    """

    def __init__(self, manifest_path: Path):
        """Initialize the parser with a path to manifest.json.

        Args:
            manifest_path: Path to the dbt manifest.json file

        Raises:
            FileNotFoundError: If the manifest file doesn't exist
            ValueError: If the manifest is not a regular file
        """
        if not manifest_path.exists():
            raise FileNotFoundError(f"Manifest file not found: {manifest_path}")
        if not manifest_path.is_file():
            raise ValueError(f"Manifest must be a regular file: {manifest_path}")

        self._manifest_path = manifest_path
        self._manifest_data: dict[str, Any] = {}
        self._nodes: dict[str, DbtNode] = {}
        self._all_nodes: dict[str, DbtNode] = {}  # includes ephemeral/sources
        self._load_manifest()

    @property
    def all_nodes(self) -> dict[str, DbtNode]:
        """All parsed nodes including sources and ephemeral models."""
        return self._all_nodes

    @property
    def adapter_type(self) -> str | None:
        """Database adapter type from manifest metadata (e.g. `"postgres"`)."""
        metadata = self._manifest_data.get("metadata", {})
        return metadata.get("adapter_type")

    @property
    def project_name(self) -> str | None:
        """dbt project name from manifest metadata."""
        metadata = self._manifest_data.get("metadata", {})
        return metadata.get("project_name")

    def _load_manifest(self) -> None:
        """Load and parse the manifest.json file."""
        with self._manifest_path.open() as f:
            self._manifest_data = json.load(f)

        self._parse_nodes()

    def _parse_nodes(self) -> None:
        """Parse all nodes from the manifest data."""
        # Parse regular nodes (models, tests, snapshots, seeds, etc.)
        nodes_data = self._manifest_data.get("nodes", {})
        for unique_id, node_data in nodes_data.items():
            dbt_node = self._create_node(unique_id, node_data)
            self._all_nodes[unique_id] = dbt_node

        # Parse sources
        sources_data = self._manifest_data.get("sources", {})
        for unique_id, source_data in sources_data.items():
            dbt_node = self._create_source_node(unique_id, source_data)
            self._all_nodes[unique_id] = dbt_node

    def _create_node(self, unique_id: str, node_data: dict[str, Any]) -> DbtNode:
        """Create a DbtNode from manifest node data."""
        return create_dbt_node_from_manifest_data(unique_id, node_data)

    def _create_source_node(
        self, unique_id: str, source_data: dict[str, Any]
    ) -> DbtNode:
        """Create a DbtNode from manifest source data."""
        return create_dbt_source_node_from_manifest_data(unique_id, source_data)

    def _resolve_dependencies_through_ephemeral(self, node: DbtNode) -> tuple[str, ...]:
        """Resolve dependencies, tracing through ephemeral models.

        Ephemeral models are compiled inline, so we need to find the
        actual executable dependencies by traversing through them.

        Args:
            node: The node to resolve dependencies for

        Returns:
            Tuple of unique_ids of executable dependencies
        """
        resolved: list[str] = []
        visited: set[str] = set()

        def collect(dep_id: str) -> None:
            if dep_id in visited:
                return
            visited.add(dep_id)

            dep_node = self._all_nodes.get(dep_id)
            if dep_node is None:
                return

            # Skip sources without relation_name
            if dep_node.resource_type == NodeType.Source and not dep_node.relation_name:
                return

            # For ephemeral nodes, trace through to their dependencies
            if dep_node.materialization == "ephemeral":
                for nested_dep in dep_node.depends_on:
                    collect(nested_dep)
                return

            # This is an executable dependency
            if dep_node.is_executable:
                resolved.append(dep_id)

        for dep_id in node.depends_on:
            collect(dep_id)

        return tuple(resolved)

    def get_executable_nodes(self) -> dict[str, DbtNode]:
        """Get all executable nodes (excluding ephemeral models and sources).

        Returns:
            Dictionary mapping unique_id to DbtNode for executable nodes.
            Dependencies are resolved through ephemeral models.
        """
        if self._nodes:
            return self._nodes

        for unique_id, node in self._all_nodes.items():
            if not node.is_executable:
                continue

            # Resolve dependencies through ephemeral models
            resolved_deps = self._resolve_dependencies_through_ephemeral(node)

            # Create new node with resolved dependencies
            resolved_node = DbtNode(
                unique_id=node.unique_id,
                name=node.name,
                resource_type=node.resource_type,
                depends_on=resolved_deps,
                depends_on_macros=node.depends_on_macros,
                fqn=node.fqn,
                materialization=node.materialization,
                relation_name=node.relation_name,
                original_file_path=node.original_file_path,
                config=node.config,
                description=node.description,
                compiled_code=node.compiled_code,
            )
            self._nodes[unique_id] = resolved_node

        return self._nodes

    def get_node_dependencies(self, node_id: str) -> list[str]:
        """Get the resolved dependencies for a specific node.

        Args:
            node_id: The unique_id of the node

        Returns:
            List of unique_ids that this node depends on (resolved through ephemeral)

        Raises:
            KeyError: If the node_id is not found
        """
        nodes = self.get_executable_nodes()
        if node_id not in nodes:
            raise KeyError(f"Node not found: {node_id}")
        return list(nodes[node_id].depends_on)

    def compute_execution_waves(
        self,
        nodes: dict[str, DbtNode] | None = None,
    ) -> list[ExecutionWave]:
        """Compute execution waves using Kahn's algorithm.

        Each wave contains nodes that can be executed in parallel.
        Wave 0 contains nodes with no dependencies. Wave N contains
        nodes whose dependencies are all in waves 0 through N-1.

        Args:
            nodes: Pre-filtered node dict to compute waves for. If None,
                all executable nodes are used.

        Returns:
            List of ExecutionWave objects in execution order

        Raises:
            ValueError: If the dependency graph contains cycles
        """
        if nodes is None:
            nodes = self.get_executable_nodes()

        if not nodes:
            return []

        # Build in-degree map (count of unresolved dependencies)
        in_degree: dict[str, int] = {}
        for node_id, node in nodes.items():
            # Only count dependencies that are in our executable nodes
            deps_in_graph = [d for d in node.depends_on if d in nodes]
            in_degree[node_id] = len(deps_in_graph)

        # Build dependents map (who depends on each node)
        dependents: dict[str, list[str]] = {node_id: [] for node_id in nodes}
        for node_id, node in nodes.items():
            for dep_id in node.depends_on:
                if dep_id in dependents:
                    dependents[dep_id].append(node_id)

        # Kahn's algorithm
        waves: list[ExecutionWave] = []
        current_wave = [node_id for node_id, degree in in_degree.items() if degree == 0]

        processed_count = 0
        wave_number = 0

        while current_wave:
            # Create wave with current nodes
            wave_nodes = [nodes[node_id] for node_id in current_wave]
            waves.append(ExecutionWave(wave_number=wave_number, nodes=wave_nodes))
            processed_count += len(current_wave)

            # Find next wave
            next_wave: list[str] = []
            for node_id in current_wave:
                for dependent_id in dependents[node_id]:
                    in_degree[dependent_id] -= 1
                    if in_degree[dependent_id] == 0:
                        next_wave.append(dependent_id)

            current_wave = next_wave
            wave_number += 1

        # Check for cycles
        if processed_count != len(nodes):
            raise ValueError(
                "Dependency graph contains cycles. "
                f"Processed {processed_count} of {len(nodes)} nodes."
            )

        return waves

    def get_macro_paths(self) -> dict[str, str | None]:
        """Get a mapping of macro unique_id to original_file_path.

        Reads the top-level `macros` section of the manifest.

        Returns:
            Dict mapping macro unique_id to its `original_file_path`
            (`None` when the macro has no path, e.g. builtins).
        """
        macros_data = self._manifest_data.get("macros", {})
        return {
            macro_id: macro_data.get("original_file_path")
            for macro_id, macro_data in macros_data.items()
        }

    def get_test_nodes(self) -> dict[str, DbtNode]:
        """Get all test nodes with dependencies resolved through ephemeral models.

        Returns:
            Dictionary mapping unique_id to DbtNode for test nodes.
            Dependencies are resolved through ephemeral models to reach
            executable ancestors.
        """
        if hasattr(self, "_test_nodes") and self._test_nodes:
            return self._test_nodes

        self._test_nodes: dict[str, DbtNode] = {}
        for unique_id, node in self._all_nodes.items():
            if node.resource_type not in _TEST_TYPES:
                continue

            resolved_deps = self._resolve_dependencies_through_ephemeral(node)
            resolved_node = DbtNode(
                unique_id=node.unique_id,
                name=node.name,
                resource_type=node.resource_type,
                depends_on=resolved_deps,
                depends_on_macros=node.depends_on_macros,
                fqn=node.fqn,
                materialization=node.materialization,
                relation_name=node.relation_name,
                original_file_path=node.original_file_path,
                config=node.config,
                description=node.description,
                compiled_code=node.compiled_code,
            )
            self._test_nodes[unique_id] = resolved_node

        return self._test_nodes

    def filter_test_nodes(
        self,
        selected_node_ids: set[str] | None = None,
        executable_node_ids: set[str] | None = None,
    ) -> dict[str, DbtNode]:
        """Filter test nodes by selection and executable parent availability.

        Args:
            selected_node_ids: If not None, only keep tests whose unique_id
                is in this set.  Pass None to keep all test nodes.
            executable_node_ids: Only keep tests whose **all** resolved
                dependencies are in this set.  This ensures a multi-model
                relationship test is excluded if one of its parent models
                was filtered out by selectors or stale-source filtering.

        Returns:
            Dictionary of filtered test nodes.
        """
        tests = self.get_test_nodes()

        if selected_node_ids is not None:
            tests = {uid: n for uid, n in tests.items() if uid in selected_node_ids}

        if executable_node_ids is not None:
            tests = {
                uid: n
                for uid, n in tests.items()
                if all(dep in executable_node_ids for dep in n.depends_on)
            }

        return tests

    def filter_nodes(
        self,
        selected_node_ids: set[str] | None = None,
    ) -> dict[str, DbtNode]:
        """Filter executable nodes by a set of unique IDs.

        Args:
            selected_node_ids: Set of unique_ids to keep. If None, returns all
                executable nodes.

        Returns:
            Dictionary of filtered executable nodes with resolved dependencies.
        """
        nodes = self.get_executable_nodes()
        if selected_node_ids is None:
            return nodes
        return {uid: node for uid, node in nodes.items() if uid in selected_node_ids}


class DbtLsError(Exception):
    """Raised when `dbt ls` fails during selector resolution."""


def resolve_selection(
    project_dir: Path,
    profiles_dir: Path,
    select: str | None = None,
    exclude: str | None = None,
    target_path: Path | None = None,
    target: str | None = None,
    log_level_file: str = "none",
) -> set[str]:
    """Resolve dbt selectors to a set of node unique_ids.

    Uses `dbt ls` under the hood, so all of dbt's selector syntax is
    supported: graph operators (`+model`, `model+`), tags (`tag:daily`),
    paths, wildcards, and indirect selection.

    Args:
        project_dir: Path to dbt project directory
        profiles_dir: Path to dbt profiles directory
        select: dbt selector expression (e.g., `"marts"`, `"tag:daily"`,
            `"+stg_users"`)
        exclude: dbt exclude expression
        target_path: Optional override for dbt target directory
        target: dbt target name (`--target` / `-t`)
        log_level_file: dbt file-level log level. Defaults to `"none"` so
            standalone callers do not write `dbt.log` for what is usually
            a quick internal lookup. The orchestrator forwards the
            configured `settings.log_level` so users can still inspect
            selector resolution in `dbt.log` when debugging.

    Returns:
        Set of unique_ids matching the selection criteria

    Raises:
        DbtLsError: If `dbt ls` fails
    """
    args: list[str] = [
        "ls",
        "--resource-type",
        "all",
        "--output",
        "json",
        "--project-dir",
        str(project_dir),
        "--profiles-dir",
        str(profiles_dir),
        # `dbt ls` is an internal implementation detail of selector
        # resolution; silence dbt's console logger so progress output
        # (e.g. "Found N models, M macros") does not leak into the
        # caller's stdout. Errors still surface via `result.exception`.
        # File-level logging follows the caller's preference so debugging
        # information remains available in `dbt.log`.
        "--log-level",
        "none",
        "--log-level-file",
        log_level_file,
    ]

    if select is not None:
        args.extend(["--select", select])
    if exclude is not None:
        args.extend(["--exclude", exclude])
    if target_path is not None:
        args.extend(["--target-path", str(target_path)])
    if target is not None:
        args.extend(["--target", target])

    # Capture warning/error events via a dbt callback so that silencing
    # the console logger does not hide actionable messages like
    # "The selection criterion ... does not match any enabled nodes".
    def _surface_event(event: EventMsg) -> None:
        try:
            if event.info.level not in _SURFACED_EVENT_LEVELS:
                return
            msg = event.info.msg
            if not msg or (isinstance(msg, str) and not msg.strip()):
                return
            if event.info.level == EventLevel.ERROR:
                logger.error("dbt ls: %s", msg)
            else:
                logger.warning("dbt ls: %s", msg)
        except Exception:
            pass

    result = dbtRunner(callbacks=[_surface_event]).invoke(args)

    if not result.success:
        raise DbtLsError(f"dbt ls failed: {result.exception or 'unknown error'}")

    # With --output json, result.result is a list of JSON strings (or dicts
    # depending on the dbt version / runner implementation).
    if not result.result:
        return set()
    unique_ids: set[str] = set()
    for row in result.result:
        parsed = json.loads(row) if isinstance(row, str) else row
        unique_ids.add(parsed["unique_id"])
    return unique_ids
