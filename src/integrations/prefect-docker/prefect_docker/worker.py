"""
Module containing the Docker worker used for executing flow runs as Docker containers.

To start a Docker worker, run the following command:

```bash
prefect worker start --pool 'my-work-pool' --type docker
```

Replace `my-work-pool` with the name of the work pool you want the worker
to poll for flow runs.

For more information about work pools and workers,
checkout out the [Prefect docs](https://www.prefect.io/docs/v3/concepts/workers).
"""

from __future__ import annotations

import enum
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import urllib.parse
import uuid
import warnings
from _thread import LockType
from dataclasses import dataclass, field
from pathlib import Path
from threading import Lock
from typing import (
    TYPE_CHECKING,
    Any,
    Generator,
    Optional,
    Tuple,
    TypeVar,
)

import anyio.abc
import docker
import docker.errors
import packaging.version
from docker import DockerClient
from docker.constants import DEFAULT_TIMEOUT_SECONDS as DEFAULT_DOCKER_TIMEOUT_SECONDS
from docker.models.containers import Container
from pydantic import Field, PrivateAttr
from slugify import slugify
from typing_extensions import Literal, ParamSpec

import prefect

# Import from the new GA path with a fallback to the legacy
# `_experimental` path so that this worker keeps working against the
# Prefect floor declared in this package's pyproject.toml.
try:
    from prefect._internal.launchers import (
        get_launcher_for_side,
        resolve_bundle_step_with_launcher,
    )
except ImportError:
    from prefect._experimental._launchers import (  # type: ignore[no-redef]
        get_launcher_for_side,
        resolve_bundle_step_with_launcher,
    )
from prefect.client.orchestration import ServerType, get_client
from prefect.client.schemas.objects import (
    Flow as APIFlow,
)
from prefect.client.schemas.objects import FlowRun
from prefect.events import Event, RelatedResource, emit_event
from prefect.exceptions import InfrastructureNotFound
from prefect.settings import PREFECT_API_URL
from prefect.states import Pending
from prefect.utilities.asyncutils import run_sync_in_worker_thread
from prefect.utilities.dockerutils import (
    format_outlier_version_name,
    get_prefect_image_name,
    parse_image_tag,
)
from prefect.utilities.processutils import command_to_string
from prefect.workers.base import BaseJobConfiguration, BaseWorker, BaseWorkerResult
from prefect_docker.credentials import DockerRegistryCredentials
from prefect_docker.types import VolumeStr, is_relative_bind_source

if TYPE_CHECKING:
    from uuid import UUID

    from prefect.client.schemas.objects import (
        FlowRun,
        WorkPool,
    )
    from prefect.client.schemas.responses import DeploymentResponse

CONTAINER_LABELS = {
    "io.prefect.version": prefect.__version__,
}


@dataclass
class _BundleStaging:
    """Transfer a mounted bundle's cleanup from submission to the Docker thread."""

    path: Path
    start_attempted: bool = False
    container_id: str | None = None
    _claimed: bool = False
    _closed: bool = False
    _lock: LockType = field(default_factory=Lock, repr=False)

    def claim(self) -> bool:
        """Claim cleanup unless submission was cancelled before the thread started."""
        with self._lock:
            if self._closed:
                return False
            self._claimed = True
            return True

    def cleanup_if_unclaimed(self) -> None:
        """Clean staging only when no Docker thread can still consume it."""
        with self._lock:
            if self._claimed:
                return
            self._closed = True
        shutil.rmtree(self.path, ignore_errors=True)


def _resolve_volumes(volumes: list[str]) -> list[str]:
    """
    Resolve explicit relative bind-mount sources (e.g. `.`, `./dir`, `../dir`)
    against the worker process's current working directory, leaving absolute
    paths, named volumes, and anonymous volumes unchanged.
    """
    resolved: list[str] = []
    for volume in volumes:
        source, sep, rest = volume.partition(":")
        if sep and is_relative_bind_source(source):
            volume = f"{os.path.abspath(source)}{sep}{rest}"
        resolved.append(volume)
    return resolved


class ImagePullPolicy(enum.Enum):
    """Enum representing the image pull policy options for a Docker container."""

    IF_NOT_PRESENT = "IfNotPresent"
    ALWAYS = "Always"
    # tries to pull the image, but if not possible it still continues
    IF_POSSIBLE = "IfPossible"
    NEVER = "Never"


def _is_missing_container_error(exc: docker.errors.APIError) -> bool:
    """
    Report if a Docker API error says that a container does not exist.

    The Docker Engine gives a 404 for a container that does not exist, but
    Docker-compatible APIs are less consistent. Podman, for example, gives a 500
    with the explanation `container <id> does not exist in database: no such
    container`.
    """
    return (
        isinstance(exc, docker.errors.NotFound)
        or "no such container" in str(exc).lower()
    )


class DockerWorkerJobConfiguration(BaseJobConfiguration):
    """
    Configuration class used by the Docker worker.

    An instance of this class is passed to the Docker worker's `run` method
    for each flow run. It contains all the information necessary to execute the
    flow run as a Docker container.

    Attributes:
        name: The name to give to created Docker containers.
        command: The command executed in created Docker containers to kick off
            flow run execution.
        env: The environment variables to set in created Docker containers.
        labels: The labels to set on created Docker containers.
        image: The image reference of a container image to use for created jobs.
            If not set, the latest Prefect image will be used.
        image_pull_policy: The image pull policy to use when pulling images.
        networks: Docker networks that created containers should be connected to.
        network_mode: The network mode for the created containers (e.g. host, bridge).
            If 'networks' is set, this cannot be set.
        auto_remove: If set, containers will be deleted on completion.
        volumes: Docker volumes that should be mounted in created containers.
            Relative bind-mount sources (e.g. `.` or `./data`) are resolved
            against the worker's current working directory.
        stream_output: If set, the output from created containers will be streamed
            to local standard output.
        container_wait_timeout: Maximum number of seconds to wait for a created
            container to exit. If not set, the worker waits indefinitely.
        mem_limit: Memory limit of created containers. Accepts a value
            with a unit identifier (e.g. 100000b, 1000k, 128m, 1g.) If a value is
            given without a unit, bytes are assumed.
        memswap_limit: Total memory (memory + swap), -1 to disable swap. Should only be
            set if `mem_limit` is also set. If `mem_limit` is set, this defaults to
            allowing the container to use as much swap as memory. For example, if
            `mem_limit` is 300m and `memswap_limit` is not set, containers can use
            600m in total of memory and swap.
        privileged: Give extended privileges to created containers.
        container_create_kwargs: Extra args for docker py when creating container.
    """

    _bundle_staging: _BundleStaging | None = PrivateAttr(default=None)

    image: str = Field(
        default_factory=get_prefect_image_name,
        description="The image reference of a container image to use for created jobs. "
        "If not set, the latest Prefect image will be used.",
        examples=["docker.io/prefecthq/prefect:3-latest"],
    )
    registry_credentials: Optional[DockerRegistryCredentials] = Field(
        default=None,
        description="Credentials for logging into a Docker registry to pull"
        " images from.",
    )
    image_pull_policy: Optional[
        Literal["IfNotPresent", "Always", "IfPossible", "Never"]
    ] = Field(
        default=None,
        description="The image pull policy to use when pulling images.",
    )
    networks: list[str] = Field(
        default_factory=list,
        description="Docker networks that created containers should be connected to.",
    )
    network_mode: Optional[str] = Field(
        default=None,
        description=(
            "The network mode for the created containers (e.g. host, bridge). If"
            " 'networks' is set, this cannot be set."
        ),
    )
    auto_remove: bool = Field(
        default=False,
        description="If set, containers will be deleted on completion.",
    )
    volumes: list[VolumeStr] = Field(
        default_factory=list,
        description="A list of volumes to mount into created containers."
        " Relative bind-mount sources (e.g. '.' or './data') are resolved"
        " against the worker's current working directory.",
        examples=["/my/local/path:/path/in/container", "./data:/path/in/container"],
    )
    stream_output: bool = Field(
        default=True,
        description=(
            "If set, the output from created containers will be streamed to local "
            "standard output."
        ),
    )
    container_wait_timeout: Optional[int] = Field(
        default=None,
        title="Container Wait Timeout",
        description=(
            "Maximum number of seconds the worker waits for a created container "
            "to exit. If the container has not exited within this time, the "
            "worker stops watching it; the container itself is not stopped. If "
            "not set, the worker waits indefinitely."
        ),
        gt=0,
    )
    mem_limit: Optional[str] = Field(
        default=None,
        title="Memory Limit",
        description=(
            "Memory limit of created containers. Accepts a value "
            "with a unit identifier (e.g. 100000b, 1000k, 128m, 1g.) "
            "If a value is given without a unit, bytes are assumed."
        ),
    )
    memswap_limit: Optional[str] = Field(
        default=None,
        title="Memory Swap Limit",
        description=(
            "Total memory (memory + swap), -1 to disable swap. Should only be "
            "set if `mem_limit` is also set. If `mem_limit` is set, this defaults to"
            "allowing the container to use as much swap as memory. For example, if "
            "`mem_limit` is 300m and `memswap_limit` is not set, containers can use "
            "600m in total of memory and swap."
        ),
    )
    privileged: bool = Field(
        default=False,
        description="Give extended privileges to created container.",
    )
    container_create_kwargs: Optional[dict[str, Any]] = Field(
        default=None,
        title="Container Configuration",
        description=(
            "Configuration for containers created by workers. See the [`docker-py` documentation](https://docker-py.readthedocs.io/en/stable/containers.html) for accepted values."
        ),
    )

    def _convert_labels_to_docker_format(self, labels: dict[str, str]):
        """Converts labels to the format expected by Docker."""
        labels = labels or {}
        new_labels = {}
        for name, value in labels.items():
            if "/" in name:
                namespace, key = name.split("/", maxsplit=1)
                new_namespace = ".".join(reversed(namespace.split(".")))
                new_labels[f"{new_namespace}.{key}"] = value
            else:
                new_labels[name] = value
        return new_labels

    def _slugify_container_name(self) -> Optional[str]:
        """
        Generates a container name to match the configured name, ensuring it is Docker
        compatible.
        """
        # Must match `/?[a-zA-Z0-9][a-zA-Z0-9_.-]+` in the end
        if not self.name:
            return None

        return (
            slugify(
                self.name,
                lowercase=False,
                # Docker does not limit length but URL limits apply eventually so
                # limit the length for safety
                max_length=250,
                # Docker allows these characters for container names
                regex_pattern=r"[^a-zA-Z0-9_.-]+",
            ).lstrip(
                # Docker does not allow leading underscore, dash, or period
                "_-."
            )
            # Docker does not allow 0 character names so cast to null if the name is
            # empty after slufification
            or None
        )

    def _base_environment(self):
        """
        If the API URL has been set update the value to ensure connectivity
        when using a bridge network by updating local connections to use the
        docker internal host unless the network mode is "host" where localhost
        is available already.
        """

        base_env = super()._base_environment()
        network_mode = self.get_network_mode()
        if (
            "PREFECT_API_URL" in base_env
            and base_env["PREFECT_API_URL"] is not None
            and network_mode != "host"
        ):
            base_env["PREFECT_API_URL"] = (
                base_env["PREFECT_API_URL"]
                .replace("localhost", "host.docker.internal")
                .replace("127.0.0.1", "host.docker.internal")
            )
        return base_env

    def prepare_for_flow_run(
        self,
        flow_run: "FlowRun",
        deployment: "DeploymentResponse | None" = None,
        flow: "APIFlow | None" = None,
        work_pool: "WorkPool | None" = None,
        worker_name: "str | None" = None,
        worker_id: "UUID | None" = None,
    ):
        """
        Prepares the flow run by setting the image, labels, and name
        attributes.
        """
        super().prepare_for_flow_run(
            flow_run, deployment, flow, work_pool, worker_name, worker_id=worker_id
        )

        self.image = self.image or get_prefect_image_name()
        self.labels = self._convert_labels_to_docker_format(
            {**self.labels, **CONTAINER_LABELS}
        )
        self.name = self._slugify_container_name()

    def get_network_mode(self) -> Optional[str]:
        """
        Returns the network mode to use for the container based on the configured
        options and the platform.
        """
        # User's value takes precedence; this may collide with the incompatible options
        # mentioned below.
        if self.network_mode:
            if sys.platform != "linux" and self.network_mode == "host":
                warnings.warn(
                    f"{self.network_mode!r} network mode is not supported on platform "
                    f"{sys.platform!r} and may not work as intended."
                )
            return self.network_mode

        # Network mode is not compatible with networks or ports (we do not support ports
        # yet though)
        if self.networks:
            return None

        # Check for a local API connection
        api_url = self.env.get("PREFECT_API_URL", PREFECT_API_URL.value())

        if api_url:
            try:
                _, netloc, _, _, _, _ = urllib.parse.urlparse(api_url)
            except Exception as exc:
                warnings.warn(
                    f"Failed to parse host from API URL {api_url!r} with exception: "
                    f"{exc}\nThe network mode will not be inferred."
                )
                return None

            host = netloc.split(":")[0]

            # If using a locally hosted API, use a host network on linux
            if sys.platform == "linux" and (host == "127.0.0.1" or host == "localhost"):
                return "host"

        # Default to unset
        return None

    def get_extra_hosts(self, docker_client: DockerClient) -> Optional[dict[str, str]]:
        """
        A host.docker.internal -> host-gateway mapping is necessary for communicating
        with the API on Linux machines. Docker Desktop on macOS will automatically
        already have this mapping.
        """
        if sys.platform == "linux" and (
            # Do not warn if the user has specified a host manually that does not use
            # a local address
            "PREFECT_API_URL" not in self.env
            or re.search(
                ".*(localhost)|(127.0.0.1)|(host.docker.internal).*",
                self.env["PREFECT_API_URL"],
            )
        ):
            user_version = packaging.version.parse(
                format_outlier_version_name(docker_client.version()["Version"])
            )
            required_version = packaging.version.parse("20.10.0")

            if user_version < required_version:
                warnings.warn(
                    "`host.docker.internal` could not be automatically resolved to"
                    " your local ip address. This feature is not supported on Docker"
                    f" Engine v{user_version}, upgrade to v{required_version}+ if you"
                    " encounter issues."
                )
                return {}
            else:
                # Compatibility for linux -- https://github.com/docker/cli/issues/2290
                # Only supported by Docker v20.10.0+ which is our minimum recommend
                # version
                return {"host.docker.internal": "host-gateway"}

    def _determine_image_pull_policy(self) -> ImagePullPolicy:
        """
        Determine the appropriate image pull policy.

        1. If they specified an image pull policy, use that.

        2. If they did not specify an image pull policy and gave us
           the "latest" tag, use ImagePullPolicy.always.

        3. If they did not specify an image pull policy and did not
           specify a tag, use ImagePullPolicy.always.

        4. If they did not specify an image pull policy and gave us
           a tag other than "latest", use ImagePullPolicy.if_not_present.

        This logic matches the behavior of Kubernetes.
        See: https://kubernetes.io/docs/concepts/containers/images/#imagepullpolicy-defaulting
        """
        if not self.image_pull_policy:
            _, tag = parse_image_tag(self.image)
            if tag == "latest" or not tag:
                return ImagePullPolicy.ALWAYS
            return ImagePullPolicy.IF_NOT_PRESENT
        return ImagePullPolicy(self.image_pull_policy)


class DockerWorkerResult(BaseWorkerResult):
    """Contains information about a completed Docker container"""


P = ParamSpec("P")
R = TypeVar("R")


class DockerWorker(BaseWorker[DockerWorkerJobConfiguration, Any, DockerWorkerResult]):
    """Prefect worker that executes flow runs within Docker containers."""

    type = "docker"
    job_configuration = DockerWorkerJobConfiguration
    _description = (
        "Execute flow runs within Docker containers. Works well for managing flow "
        "execution environments via Docker images. Requires access to a running "
        "Docker daemon."
    )
    _display_name = "Docker"
    _documentation_url = "https://www.prefect.io/docs/integrations/prefect-docker"
    _logo_url = "https://images.ctfassets.net/gm98wzqotmnx/2IfXXfMq66mrzJBDFFCHTp/6d8f320d9e4fc4393f045673d61ab612/Moby-logo.png?h=250"  # noqa

    def __init__(
        self, *args: Any, test_mode: Optional[bool] = None, **kwargs: Any
    ) -> None:
        if test_mode is None:
            self.test_mode = bool(os.getenv("PREFECT_DOCKER_TEST_MODE", False))
        else:
            self.test_mode = test_mode
        self.__tmp_dir = None
        super().__init__(*args, **kwargs)

    @property
    def _tmp_dir(self) -> str:
        """Returns a temporary directory for the worker."""
        if self.__tmp_dir is None:
            self.__tmp_dir = tempfile.mkdtemp()
        return self.__tmp_dir

    async def setup(self):
        if not self.test_mode:
            self._client = get_client()
            if self._client.server_type == ServerType.EPHEMERAL:
                raise RuntimeError(
                    "Docker worker cannot be used with an ephemeral server. Please set"
                    " PREFECT_API_URL to the URL for your Prefect API instance. You"
                    " can use a local Prefect API instance by running `prefect server"
                    " start`."
                )

        return await super().setup()

    async def _initiate_run(
        self,
        flow_run: "FlowRun",
        configuration: DockerWorkerJobConfiguration,
    ):
        """
        Initiates a flow run within a Docker container. This method does not wait for the flow run to complete.
        """
        await run_sync_in_worker_thread(self._create_and_start_container, configuration)

    async def run(
        self,
        flow_run: "FlowRun",
        configuration: DockerWorkerJobConfiguration,
        task_status: Optional[anyio.abc.TaskStatus[str]] = None,
    ) -> DockerWorkerResult:
        """
        Executes a flow run within a Docker container and waits for the flow run
        to complete.
        """
        if configuration._bundle_staging is not None:
            return await run_sync_in_worker_thread(
                self._run_container_with_bundle,
                configuration,
                configuration._bundle_staging,
            )

        # The `docker` library uses requests instead of an async http library so it must
        # be run in a thread to avoid blocking the event loop.
        container, created_event = await run_sync_in_worker_thread(
            self._create_and_start_container, configuration
        )
        container_pid = self._get_infrastructure_pid(container_id=container.id)

        # Mark as started and return the infrastructure id
        if task_status:
            task_status.started(container_pid)

        # Monitor the container
        container = await run_sync_in_worker_thread(
            self._watch_container_safe, container, configuration, created_event
        )

        exit_code = container.attrs["State"].get("ExitCode")
        return DockerWorkerResult(
            status_code=exit_code if exit_code is not None else -1,
            identifier=container_pid,
        )

    def _run_container_with_bundle(
        self, configuration: DockerWorkerJobConfiguration, staging: _BundleStaging
    ) -> DockerWorkerResult:
        """Own a mounted bundle through Docker execution, even after cancellation."""
        if not staging.claim():
            raise RuntimeError("Docker submission was cancelled before launch")
        completed = False
        try:
            container, created_event = self._create_and_start_container(
                configuration, staging=staging
            )
            container_pid = self._get_infrastructure_pid(container_id=container.id)
            container = self._watch_container_safe(
                container, configuration, created_event
            )
            completed = True
            exit_code = container.attrs["State"].get("ExitCode")
            return DockerWorkerResult(
                status_code=exit_code if exit_code is not None else -1,
                identifier=container_pid,
            )
        finally:
            if completed or not staging.start_attempted:
                shutil.rmtree(staging.path, ignore_errors=True)
            else:
                self._logger.warning(
                    "Retaining bundle directory %s because Docker container %s "
                    "may still be running. Remove it after confirming the container has stopped.",
                    staging.path,
                    staging.container_id,
                )

    async def _submit_adhoc_run(
        self,
        flow: prefect.Flow[..., R],
        parameters: dict[str, Any] | None = None,
        job_variables: dict[str, Any] | None = None,
        task_status: anyio.abc.TaskStatus[FlowRun] | None = None,
        flow_run: FlowRun | None = None,
    ):
        """
        Submit a flow to run in a Docker container.
        """
        try:
            from prefect.bundles import (
                convert_step_to_command,
                create_bundle_for_flow_run,
            )

            _bundle_execute_module = "prefect.bundles.execute"
        except ImportError:
            from prefect._experimental.bundles import (  # type: ignore[no-redef]
                convert_step_to_command,
                create_bundle_for_flow_run,
            )

            _bundle_execute_module = "prefect._experimental.bundles.execute"

        storage_configured_on_work_pool = (
            self.work_pool.storage_configuration.bundle_upload_step is not None
            and self.work_pool.storage_configuration.bundle_execution_step is not None
        )

        bundle_key = str(uuid.uuid4())
        submission_dir = Path(self._tmp_dir) / bundle_key
        upload_command = None
        upload_step = None
        flow_launcher = getattr(flow, "launcher", None)
        if not storage_configured_on_work_pool:
            execution_launcher = get_launcher_for_side(flow_launcher, "execution")
            execute_step_args: dict[str, Any] = {}
            if execution_launcher is None:
                execute_step_args["requires"] = "prefect"
            else:
                execute_step_args["launcher"] = execution_launcher

            execute_command = convert_step_to_command(
                {_bundle_execute_module: execute_step_args},
                f"/tmp/{bundle_key}",
            )
            job_variables = (job_variables or {}) | {
                "command": command_to_string(execute_command),
            }
        else:
            if TYPE_CHECKING:
                assert (
                    self.work_pool.storage_configuration.bundle_upload_step is not None
                )
                assert (
                    self.work_pool.storage_configuration.bundle_execution_step
                    is not None
                )
            upload_step = resolve_bundle_step_with_launcher(
                self.work_pool.storage_configuration.bundle_upload_step,
                flow_launcher,
                "upload",
            )
            execute_step = resolve_bundle_step_with_launcher(
                self.work_pool.storage_configuration.bundle_execution_step,
                flow_launcher,
                "execution",
            )
            upload_command = convert_step_to_command(
                upload_step,
                bundle_key,
                quiet=True,
            )
            execute_command = convert_step_to_command(execute_step, bundle_key)

            job_variables = (job_variables or {}) | {
                "command": command_to_string(execute_command)
            }

        if flow_run is None:
            flow_run = await self.client.create_flow_run(
                flow,
                parameters=parameters,
                state=Pending(),
                job_variables=job_variables,
                work_pool_name=self.work_pool.name,
            )
        else:
            # Reuse existing flow run - set state to Pending for retry
            await self.client.set_flow_run_state(
                flow_run.id,
                Pending(),
                force=True,
            )
        if task_status is not None:
            # Emit the flow run object to .submit to allow it to return a future as soon as possible
            task_status.started(flow_run)
        # Avoid an API call to get the flow
        api_flow = APIFlow(id=flow_run.flow_id, name=flow.name, labels={})
        logger = self.get_flow_run_logger(flow_run)

        configuration = await self.job_configuration.from_template_and_values(
            base_job_template=self.work_pool.base_job_template,
            values=job_variables,
            client=self._client,
        )
        if not storage_configured_on_work_pool:
            # Add the bundle mount after resolving the template's configured volumes.
            configuration.volumes = [*configuration.volumes, f"{submission_dir}:/tmp/"]
        configuration.prepare_for_flow_run(
            flow_run=flow_run,
            flow=api_flow,
            work_pool=self.work_pool,
            worker_name=self.name,
            worker_id=self.backend_id,
        )

        try:
            creation_result = create_bundle_for_flow_run(flow=flow, flow_run=flow_run)
        except Exception as exc:
            logger.exception(
                "Failed to create execution bundle for flow run '%s'.", flow_run.id
            )
            message = (
                f"Flow run bundle could not be created: {type(exc).__name__}: {exc}"
            )
            await self._propose_crashed_state(flow_run, message)
            return

        bundle = creation_result["bundle"]
        zip_path = creation_result["zip_path"]
        files_key = bundle.get("files_key")
        staging = _BundleStaging(submission_dir)
        try:
            # Each submission owns its staging directory even when included files
            # have the same content-addressed storage key.
            submission_dir.mkdir()
            await anyio.Path(submission_dir / bundle_key).write_bytes(
                json.dumps(bundle).encode("utf-8")
            )

            if zip_path and files_key:
                sidecar_dest = submission_dir / files_key
                sidecar_dest.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(zip_path, sidecar_dest)

            if upload_command:
                try:
                    full_command = upload_command + [bundle_key]
                    logger.debug(
                        "Uploading execution bundle with command: %s", full_command
                    )
                    await anyio.run_process(full_command, cwd=submission_dir)

                    if zip_path and files_key and upload_step is not None:
                        sidecar_command = convert_step_to_command(
                            upload_step, files_key, quiet=True
                        ) + [files_key]
                        logger.debug(
                            "Uploading sidecar zip with command: %s", sidecar_command
                        )
                        await anyio.run_process(sidecar_command, cwd=submission_dir)
                except subprocess.CalledProcessError as e:
                    raise RuntimeError(e.stderr.decode("utf-8")) from e

            if storage_configured_on_work_pool:
                # Storage-backed containers never consume the local staging files.
                staging.cleanup_if_unclaimed()
            else:
                configuration._bundle_staging = staging
            result = await self.run(flow_run=flow_run, configuration=configuration)

            if result.status_code != 0:
                await self._propose_crashed_state(
                    flow_run,
                    (
                        "Flow run infrastructure exited with non-zero status code"
                        f" {result.status_code}."
                    ),
                )
        except Exception as exc:
            logger.exception(
                f"Failed to submit flow run '{flow_run.id}' to infrastructure."
            )
            message = f"Flow run could not be submitted to infrastructure:\n{exc!r}"
            await self._propose_crashed_state(flow_run, message)
        finally:
            staging.cleanup_if_unclaimed()
            if zip_path:
                try:
                    zip_path.unlink(missing_ok=True)
                    if zip_path.parent.name.startswith("prefect-zip-"):
                        shutil.rmtree(zip_path.parent, ignore_errors=True)
                except OSError as cleanup_error:
                    logger.debug("Failed to clean up sidecar zip: %s", cleanup_error)

    def _get_client(self):
        """Returns a docker client."""
        try:
            with warnings.catch_warnings():
                # Silence warnings due to use of deprecated methods within dockerpy
                # See https://github.com/docker/docker-py/pull/2931
                warnings.filterwarnings(
                    "ignore",
                    message="distutils Version classes are deprecated.*",
                    category=DeprecationWarning,
                )
                timeout = int(
                    os.environ.get(
                        "DOCKER_CLIENT_TIMEOUT", DEFAULT_DOCKER_TIMEOUT_SECONDS
                    )
                )
                docker_client = docker.from_env(timeout=timeout)

        except docker.errors.DockerException as exc:
            raise RuntimeError("Could not connect to Docker.") from exc

        return docker_client

    def _get_infrastructure_pid(self, container_id: str) -> str:
        """Generates a Docker infrastructure_pid string in the form of
        `<docker_host_base_url>:<container_id>`.
        """
        docker_client = self._get_client()
        base_url = docker_client.api.base_url
        docker_client.close()
        return f"{base_url}:{container_id}"

    def _parse_infrastructure_pid(self, infrastructure_pid: str) -> Tuple[str, str]:
        """Splits a Docker infrastructure_pid into its component parts"""

        # base_url can contain `:` so we only want the last item of the split
        base_url, container_id = infrastructure_pid.rsplit(":", 1)
        return base_url, str(container_id)

    def _build_container_settings(
        self,
        docker_client: "DockerClient",
        configuration: DockerWorkerJobConfiguration,
    ) -> dict[str, Any]:
        """Builds a dictionary of container settings to pass to the Docker API."""
        network_mode = configuration.get_network_mode()

        container_create_kwargs = (
            configuration.container_create_kwargs
            if configuration.container_create_kwargs
            else {}
        )

        # Check if volumes are being passed through container_create_kwargs
        if "volumes" in container_create_kwargs:
            warnings.warn(
                "volumes should be specified in job_variables rather than container_create_kwargs. "
                "Use job_variables={'volumes': ['/host/path:/container/path']} instead. "
                "The volumes in container_create_kwargs will be ignored.",
                UserWarning,
                stacklevel=2,
            )

        container_create_kwargs = {
            k: v
            for k, v in container_create_kwargs.items()
            if k not in configuration.__class__.model_fields.keys()
        }

        # Get extra_hosts from configuration
        extra_hosts = configuration.get_extra_hosts(docker_client)

        # If user provided extra_hosts in container_create_kwargs, merge them
        if "extra_hosts" in container_create_kwargs:
            user_extra_hosts = container_create_kwargs.pop("extra_hosts")
            if extra_hosts:
                # Merge user's extra_hosts with the auto-generated ones
                # Convert list format to dict if necessary
                if isinstance(user_extra_hosts, list):
                    for host_entry in user_extra_hosts:
                        if ":" in host_entry:
                            host, ip = host_entry.split(":", 1)
                            extra_hosts[host] = ip
                elif isinstance(user_extra_hosts, dict):
                    extra_hosts.update(user_extra_hosts)
            else:
                # No auto-generated extra_hosts, use user's directly
                extra_hosts = user_extra_hosts

        return dict(
            image=configuration.image,
            network=configuration.networks[0] if configuration.networks else None,
            network_mode=network_mode,
            command=configuration.command,
            environment=configuration.env,
            auto_remove=configuration.auto_remove,
            labels=configuration.labels,
            extra_hosts=extra_hosts,
            name=configuration.name,
            volumes=_resolve_volumes(configuration.volumes),
            mem_limit=configuration.mem_limit,
            memswap_limit=configuration.memswap_limit,
            privileged=configuration.privileged,
            **container_create_kwargs,
        )

    def _create_and_start_container(
        self,
        configuration: DockerWorkerJobConfiguration,
        *,
        staging: _BundleStaging | None = None,
    ) -> Tuple["Container", Event]:
        """Creates and starts a Docker container."""
        docker_client = self._get_client()
        try:
            container_settings = self._build_container_settings(
                docker_client, configuration
            )

            if self._should_pull_image(docker_client, configuration=configuration):
                try:
                    # Only authenticate to the registry when we actually need to pull an image.
                    # This prevents unnecessary authentication attempts when the image already
                    # exists locally, improving resilience when registries are unavailable.
                    if configuration.registry_credentials:
                        self._logger.info("Logging into Docker registry...")
                        docker_client.login(
                            username=configuration.registry_credentials.username,
                            password=configuration.registry_credentials.password.get_secret_value(),
                            registry=configuration.registry_credentials.registry_url,
                            reauth=configuration.registry_credentials.reauth,
                        )
                    self._logger.info(f"Pulling image {configuration.image!r}...")

                    self._pull_image(docker_client, configuration)
                except Exception as exc:
                    image_pull_policy = configuration._determine_image_pull_policy()
                    if image_pull_policy is not ImagePullPolicy.IF_POSSIBLE:
                        raise exc
                    else:
                        self._logger.warning(
                            f"We could not pull the image {configuration.image!r}. But because ImagePullPolicy is set to '{ImagePullPolicy.IF_POSSIBLE}' we still continue. Maybe we have an local one."
                            f"\nPulling failed with:\n{exc}"
                        )
                        # if pull policy is if_possible, we check if a local image exists. If yes this will be used, otherwise it will raise a detailed exception
                        try:
                            docker_client.images.get(configuration.image)
                        except docker.errors.ImageNotFound as exc_image_not_found:
                            # this fail results from different exceptions
                            """
                            # if we use one day python >=3.11
                            docker_errors = [exc, exc_image_not_found]
                            raise ExceptionGroup(
                                f"Docker image {configuration.image!r} could neither be pulled online nor found locally.",
                                docker_errors,
                            )
                            """
                            error_message = (
                                f"Docker operation completely failed for {configuration.image!r}:\n"
                                f"-> [1. Login/Pull Error]: {exc}\n\n"
                                f"-> [2. Local Error]: {exc_image_not_found}\n\n"
                                f"-> NOTE: Because ImagePullPolicy was set to '{ImagePullPolicy.IF_POSSIBLE}', "
                                f"a local fallback was attempted after the pull failed, but the image could not be found locally either."
                            )
                            raise RuntimeError(error_message) from exc_image_not_found

            try:
                self._logger.info(
                    f"Creating Docker container {container_settings['name']!r}..."
                )
                container = self._create_container(docker_client, **container_settings)
                if staging is not None:
                    staging.container_id = container.id
                self._logger.info(
                    f"Docker container {container.name!r} created successfully."
                )
            except Exception as exc:
                self._emit_container_creation_failed_event(configuration)
                raise exc

            created_event = self._emit_container_status_change_event(
                container, configuration
            )

            # Add additional networks after the container is created; only one network can
            # be attached at creation time
            if len(configuration.networks) > 1:
                for network_name in configuration.networks[1:]:
                    network = docker_client.networks.get(network_name)
                    network.connect(container)

            # A created container cannot consume the mount until we start it.
            # Keep all local validation, creation, inspection, and network setup
            # in the preparation phase. Once start is attempted, a lost response
            # can hide a running container, so only confirmed completion permits
            # cleanup. This boundary does not depend on exception types.
            if staging is not None:
                staging.start_attempted = True
            container.start()

            return container, created_event

        finally:
            docker_client.close()

    def _watch_container_safe(
        self,
        container: "Container",
        configuration: DockerWorkerJobConfiguration,
        created_event: Event,
    ) -> "Container":
        """Watches a container for completion, handling any errors that may occur."""
        # Monitor the container capturing the latest snapshot while capturing
        # not found errors
        docker_client = self._get_client()

        try:
            seen_statuses = {container.status}
            last_event = created_event
            for latest_container in self._watch_container(
                docker_client, container.id, configuration
            ):
                container = latest_container
                if container.status not in seen_statuses:
                    seen_statuses.add(container.status)
                    last_event = self._emit_container_status_change_event(
                        container, configuration, last_event=last_event
                    )

        except docker.errors.APIError as exc:
            # The container was removed during watching
            if not (
                isinstance(exc, docker.errors.NotFound)
                or (configuration.auto_remove and _is_missing_container_error(exc))
            ):
                raise
            self._logger.warning(
                f"Docker container {container.name} was removed before we could wait "
                "for its completion."
            )
        finally:
            docker_client.close()

        return container

    def _watch_container(
        self,
        docker_client: "DockerClient",
        container_id: str,
        configuration: DockerWorkerJobConfiguration,
    ) -> Generator[None, None, "Container"]:
        """
        Watches a container for completion, yielding the latest container
        snapshot on each iteration.
        """
        container: "Container" = docker_client.containers.get(container_id)

        status = container.status
        self._logger.info(
            f"Docker container {container.name!r} has status {container.status!r}"
        )
        yield container

        if configuration.stream_output:
            try:
                for log in container.logs(stream=True):
                    log: bytes
                    print(log.decode().rstrip())
            except docker.errors.APIError as exc:
                if "marked for removal" in str(exc):
                    self._logger.warning(
                        f"Docker container {container.name} was marked for removal"
                        " before logs could be retrieved. Output will not be"
                        " streamed. "
                    )
                elif configuration.auto_remove and _is_missing_container_error(exc):
                    self._logger.warning(
                        f"Docker container {container.name} was removed before logs"
                        " could be retrieved. Output will not be streamed."
                    )
                else:
                    self._logger.exception(
                        "An unexpected Docker API error occurred while streaming output "
                        f"from container {container.name}."
                    )

            container.reload()
            if container.status != status:
                self._logger.info(
                    f"Docker container {container.name!r} has status"
                    f" {container.status!r}"
                )
            yield container

        wait_result = container.wait(timeout=configuration.container_wait_timeout)
        try:
            container.reload()
        except Exception as exc:
            # The wait response already has the exit code, so inspecting the
            # exited container is best-effort: auto-removal can delete it first,
            # and the Docker API can fail or time out.
            if not (
                configuration.auto_remove
                and isinstance(exc, docker.errors.APIError)
                and _is_missing_container_error(exc)
            ):
                self._logger.warning(
                    f"Could not inspect Docker container {container.name!r} after"
                    f" it exited, so its status may be out of date: {exc}"
                )
        container.attrs["State"]["ExitCode"] = wait_result["StatusCode"]
        self._logger.info(
            f"Docker container {container.name!r} has status {container.status!r}"
        )
        yield container

    def _should_pull_image(
        self, docker_client: "DockerClient", configuration: DockerWorkerJobConfiguration
    ) -> bool:
        """
        Decide whether we need to pull the Docker image.
        """
        image_pull_policy = configuration._determine_image_pull_policy()

        if image_pull_policy in (
            ImagePullPolicy.ALWAYS,
            ImagePullPolicy.IF_POSSIBLE,
        ):
            return True
        elif image_pull_policy is ImagePullPolicy.NEVER:
            return False
        elif image_pull_policy is ImagePullPolicy.IF_NOT_PRESENT:
            try:
                # NOTE: images.get() wants the tag included with the image
                # name, while images.pull() wants them split.
                docker_client.images.get(configuration.image)
            except docker.errors.ImageNotFound:
                self._logger.debug(
                    f"Could not find Docker image locally: {configuration.image}"
                )
                return True
        return False

    def _pull_image(
        self, docker_client: "DockerClient", configuration: DockerWorkerJobConfiguration
    ):
        """
        Pull the image we're going to use to create the container.

        Uses the low-level Docker API with streaming to detect errors that the
        high-level docker_client.images.pull() silently swallows. The high-level
        API discards every stream chunk without checking for errors, then returns
        whatever image exists locally — including a stale cached version if the
        pull failed silently (e.g. due to disk-full or network errors).

        See: https://github.com/docker/docker-py/issues/2286
        """
        image, tag = parse_image_tag(configuration.image)

        for line in docker_client.api.pull(image, tag=tag, stream=True, decode=True):
            if "error" in line:
                raise RuntimeError(
                    f"Docker pull failed for {configuration.image}: {line['error']}"
                )

        return docker_client.images.get(configuration.image)

    def _create_container(self, docker_client: "DockerClient", **kwargs) -> "Container":
        """
        Create a docker container with retries on name conflicts.

        If the container already exists with the given name, an incremented index is
        added.
        """
        # Create the container with retries on name conflicts (with an incremented idx)
        index = 0
        container = None
        name = original_name = kwargs.pop("name")

        while not container:
            try:
                display_name = repr(name) if name else "with auto-generated name"
                self._logger.info(f"Creating Docker container {display_name}...")
                container = docker_client.containers.create(name=name, **kwargs)
            except docker.errors.APIError as exc:
                if "Conflict" in str(exc) and "container name" in str(exc):
                    self._logger.info(
                        f"Docker container name {display_name} already exists; "
                        "retrying..."
                    )
                    index += 1
                    name = f"{original_name}-{index}"
                else:
                    raise

        self._logger.info(
            f"Docker container {container.name!r} has status {container.status!r}"
        )
        return container

    def _container_as_resource(self, container: "Container") -> dict[str, str]:
        """Convert a container to a resource dictionary"""
        return {
            "prefect.resource.id": f"prefect.docker.container.{container.id}",
            "prefect.resource.name": container.name,
        }

    def _emit_container_creation_failed_event(
        self, configuration: DockerWorkerJobConfiguration
    ) -> Event:
        """Emit a Prefect event when a docker container fails to be created."""
        return emit_event(
            event="prefect.docker.container.creation-failed",
            resource=self._event_resource(),
            related=self._event_related_resources(configuration=configuration),
        )

    def _emit_container_status_change_event(
        self,
        container: "Container",
        configuration: DockerWorkerJobConfiguration,
        last_event: Optional[Event] = None,
    ) -> Event:
        """Emit a Prefect event for a Docker container event."""
        related = self._event_related_resources(configuration=configuration)

        worker_resource = self._event_resource()
        worker_resource["prefect.resource.role"] = "worker"
        worker_related_resource = RelatedResource(worker_resource)

        return emit_event(
            event=f"prefect.docker.container.{container.status.lower()}",
            resource=self._container_as_resource(container),
            related=related + [worker_related_resource],
            follows=last_event,
        )

    async def kill_infrastructure(
        self,
        infrastructure_pid: str,
        configuration: DockerWorkerJobConfiguration,
        grace_seconds: int = 30,
    ) -> None:
        """
        Kill a Docker container.

        Args:
            infrastructure_pid: The infrastructure identifier in format
                "docker_host_base_url:container_id".
            configuration: The job configuration (not used for Docker but kept
                for API compatibility).
            grace_seconds: Time to allow for graceful shutdown before force killing.

        Raises:
            InfrastructureNotFound: If the container doesn't exist.
        """
        base_url, container_id = self._parse_infrastructure_pid(infrastructure_pid)

        await run_sync_in_worker_thread(
            self._stop_container, container_id, grace_seconds
        )

    def _stop_container(self, container_id: str, grace_seconds: int) -> None:
        """
        Stop a Docker container.

        Args:
            container_id: The ID of the container to stop.
            grace_seconds: Time to allow for graceful shutdown before force killing.

        Raises:
            InfrastructureNotFound: If the container doesn't exist.
        """
        docker_client = self._get_client()

        try:
            container = docker_client.containers.get(container_id)
            container.stop(timeout=grace_seconds)
            self._logger.info(f"Stopped Docker container {container_id!r}")
        except docker.errors.NotFound:
            raise InfrastructureNotFound(f"Docker container {container_id!r} not found")
        finally:
            docker_client.close()
