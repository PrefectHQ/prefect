from __future__ import annotations

import inspect
import os
from copy import deepcopy
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable, Optional

from rich.markup import escape
from rich.panel import Panel

from prefect.cli._prompts import (
    confirm,
    prompt,
    prompt_build_custom_docker_image,
    prompt_entrypoint,
    prompt_push_custom_docker_image,
    prompt_select_work_pool,
)
from prefect.cli._utilities import print_verbatim
from prefect.client.orchestration import get_client
from prefect.client.schemas.filters import WorkerFilter
from prefect.client.schemas.objects import ConcurrencyLimitStrategy
from prefect.deployments.base import (
    _deployment_already_saved_to_prefect_file,
    _save_deployment_to_prefect_file,
)
from prefect.deployments.runner import RunnerDeployment
from prefect.deployments.steps.core import _validate_steps, run_steps
from prefect.exceptions import ObjectNotFound
from prefect.flows import load_flow_from_entrypoint
from prefect.settings import get_current_settings
from prefect.utilities.callables import parameter_schema
from prefect.utilities.collections import get_from_dict
from prefect.utilities.templating import (
    apply_values,
    resolve_block_document_references,
    resolve_variables,
)

from ._actions import (
    _generate_actions_for_remote_flow_storage,
    _generate_default_pull_action,
)
from ._config import (
    _apply_cli_options_to_deploy_config,
    _handle_deprecated_schedule_fields,
    _merge_with_default_deploy_config,
)
from ._schedules import _construct_schedules
from ._sla import (
    _create_slas,
    _gather_deployment_sla_definitions,
    _initialize_deployment_slas,
)
from ._storage import _PullStepStorage
from ._triggers import (
    _create_deployment_triggers,
    _gather_deployment_trigger_definitions,
    _initialize_deployment_triggers,
)

if TYPE_CHECKING:
    from rich.console import Console

    from prefect.client.orchestration import PrefectClient


def _check_steps(
    steps_by_action: dict[str, list[dict[str, Any]]], console: "Console"
) -> None:
    """
    Check the build, push and pull steps of a deployment before any of them run.

    Raises:
        ValueError: If any of the steps are invalid
    """
    actions: list[str] = []
    steps_to_validate: list[tuple[dict[str, Any], bool]] = []
    version_may_change = False
    for action, steps in steps_by_action.items():
        if action == "pull":
            # Pull steps do not run in the same environment as build and push steps
            version_may_change = False
        for step in filter(None, steps):
            actions.append(action)
            steps_to_validate.append((step, version_may_change))
            # For example, a step can change the working directory or install a package
            version_may_change = True

    errors: list[str] = []
    for action, exc in zip(actions, _validate_steps(steps_to_validate)):
        if isinstance(exc, ValueError):
            errors.append(f"- {action}: {exc}")
        # A build or push step that cannot be loaded may still be installed by `requires`
        # or an earlier step. It runs on this machine right after this check.
        elif exc and (exc.loaded or action == "pull"):
            if exc.script_traceback:
                print_verbatim(exc.script_traceback)
            console.print(
                f"Unable to check {action} step: {escape(str(exc))}",
                style="yellow",
                soft_wrap=True,
            )
    if errors:
        raise ValueError("\n".join(["Invalid deployment steps:", *errors]))


async def _run_single_deploy(
    deploy_config: dict[str, Any],
    actions: dict[str, Any],
    options: dict[str, Any] | None = None,
    client: Optional["PrefectClient"] = None,
    prefect_file: Path = Path("prefect.yaml"),
    *,
    console: "Console",
    is_interactive: Callable[[], bool],
):
    client = client or get_client()
    deploy_config = deepcopy(deploy_config) if deploy_config else {}
    actions = deepcopy(actions) if actions else {}
    options = deepcopy(options) if options else {}

    deploy_config = _merge_with_default_deploy_config(deploy_config)
    deploy_config = _handle_deprecated_schedule_fields(deploy_config)
    (
        deploy_config,
        variable_overrides,
    ) = _apply_cli_options_to_deploy_config(deploy_config, options, console=console)

    build_steps = deploy_config.get("build", actions.get("build")) or []
    push_steps = deploy_config.get("push", actions.get("push")) or []
    pull_steps = deploy_config.get("pull", actions.get("pull")) or []

    # An explicit empty `pull: []` (deployment-level takes precedence over the
    # top-level definition) means "no pull steps". This differs from an
    # omitted/`null` pull, which triggers default pull-action generation.
    effective_pull = (
        deploy_config["pull"] if "pull" in deploy_config else actions.get("pull")
    )
    explicit_no_pull = effective_pull == []

    deploy_config = await resolve_block_document_references(deploy_config)
    deploy_config = await resolve_variables(deploy_config)

    # check for env var placeholders early so users can pass work pool names, etc.
    deploy_config = apply_values(deploy_config, os.environ, remove_notset=False)

    if not deploy_config.get("entrypoint"):
        if not is_interactive():
            raise ValueError(
                "An entrypoint must be provided:\n\n"
                " \tprefect deploy path/to/file.py:flow_function\n\n"
                "You can also provide an entrypoint in a prefect.yaml file."
            )
        deploy_config["entrypoint"] = await prompt_entrypoint(console)

    flow = load_flow_from_entrypoint(deploy_config["entrypoint"])

    deploy_config["flow_name"] = flow.name

    # These fall back to the top-level steps in the same way as when they are used below
    _check_steps(
        {
            "build": build_steps,
            "push": push_steps or actions.get("push") or [],
            "pull": [] if explicit_no_pull else pull_steps or actions.get("pull") or [],
        },
        console=console,
    )

    deployment_name = deploy_config.get("name")
    if not deployment_name:
        if not is_interactive():
            raise ValueError("A deployment name must be provided.")
        deploy_config["name"] = prompt("Deployment name", default="default")

    deploy_config["parameter_openapi_schema"] = parameter_schema(flow)

    work_pool_name = get_from_dict(deploy_config, "work_pool.name")

    # determine work pool
    if work_pool_name:
        try:
            work_pool = await client.read_work_pool(deploy_config["work_pool"]["name"])

            # dont allow submitting to prefect-agent typed work pools
            if work_pool.type == "prefect-agent":
                if not is_interactive():
                    raise ValueError(
                        "Cannot create a project-style deployment with work pool of"
                        " type 'prefect-agent'. If you wish to use an agent with"
                        " your deployment, please use the `prefect deployment"
                        " build` command."
                    )
                console.print(
                    "You've chosen a work pool with type 'prefect-agent' which"
                    " cannot be used for project-style deployments. Let's pick"
                    " another work pool to deploy to."
                )
                deploy_config["work_pool"]["name"] = await prompt_select_work_pool(
                    console
                )
        except ObjectNotFound:
            raise ValueError(
                "This deployment configuration references work pool"
                f" {deploy_config['work_pool']['name']!r} which does not exist. This"
                " means no worker will be able to pick up its runs. You can create a"
                " work pool in the Prefect UI."
            )
    else:
        if not is_interactive():
            raise ValueError(
                "A work pool is required to deploy this flow. Please specify a work"
                " pool name via the '--pool' flag or in your prefect.yaml file."
            )
        if not isinstance(deploy_config.get("work_pool"), dict):
            deploy_config["work_pool"] = {}
        deploy_config["work_pool"]["name"] = await prompt_select_work_pool(
            console=console
        )

    docker_build_steps = [
        "prefect_docker.deployments.steps.build_docker_image",
    ]

    docker_push_steps = [
        "prefect_docker.deployments.steps.push_docker_image",
    ]

    docker_build_step_exists = any(
        any(step in action for step in docker_build_steps)
        for action in deploy_config.get("build", actions.get("build")) or []
    )

    update_work_pool_image = False

    build_step_set_to_null = "build" in deploy_config and (
        deploy_config["build"] is None
        or deploy_config["build"] == {}
        or deploy_config["build"] == []
    )

    work_pool = await client.read_work_pool(deploy_config["work_pool"]["name"])

    image_properties = (
        work_pool.base_job_template.get("variables", {})
        .get("properties", {})
        .get("image", {})
    )
    image_is_configurable = (
        "image"
        in work_pool.base_job_template.get("variables", {}).get("properties", {})
        and image_properties.get("type") == "string"
        and not image_properties.get("enum")
    )

    if (
        is_interactive()
        and not docker_build_step_exists
        and not build_step_set_to_null
        and image_is_configurable
    ):
        build_docker_image_step = await prompt_build_custom_docker_image(
            console, deploy_config
        )
        if build_docker_image_step is not None:
            if not get_from_dict(deploy_config, "work_pool.job_variables.image"):
                update_work_pool_image = True

            (
                push_docker_image_step,
                updated_build_docker_image_step,
            ) = await prompt_push_custom_docker_image(
                console, deploy_config, build_docker_image_step
            )

            if actions.get("build"):
                actions["build"].append(updated_build_docker_image_step)
            else:
                actions["build"] = [updated_build_docker_image_step]

            if push_docker_image_step is not None:
                if actions.get("push"):
                    actions["push"].append(push_docker_image_step)
                else:
                    actions["push"] = [push_docker_image_step]

        build_steps = deploy_config.get("build", actions.get("build")) or []
        push_steps = deploy_config.get("push", actions.get("push")) or []

    docker_push_step_exists = any(
        any(step in action for step in docker_push_steps)
        for action in deploy_config.get("push", actions.get("push")) or []
    )

    ## CONFIGURE PUSH and/or PULL STEPS FOR REMOTE FLOW STORAGE
    if (
        is_interactive()
        and not explicit_no_pull
        and not (deploy_config.get("pull") or actions.get("pull"))
        and not docker_push_step_exists
        and confirm(
            (
                "Your Prefect workers will need access to this flow's code in order to"
                " run it. Would you like your workers to pull your flow code from a"
                " remote storage location when running this flow?"
            ),
            default=True,
            console=console,
        )
    ):
        actions = await _generate_actions_for_remote_flow_storage(
            console=console, deploy_config=deploy_config, actions=actions
        )

    # Prefer the originally captured pull_steps (taken before resolution) to
    # preserve unresolved block placeholders in the deployment spec. Only fall
    # back to the config/actions/default if no pull steps were provided. An
    # explicit empty `pull: []` disables pull steps entirely and skips default
    # pull-action generation.
    if explicit_no_pull:
        pull_steps = []
    else:
        pull_steps = (
            pull_steps
            or deploy_config.get("pull")
            or actions.get("pull")
            or await _generate_default_pull_action(
                console,
                deploy_config=deploy_config,
                actions=actions,
                is_interactive=is_interactive,
            )
        )

    ## RUN BUILD AND PUSH STEPS
    step_outputs: dict[str, Any] = {}
    if build_steps:
        console.print("Running deployment build steps...")
        step_outputs.update(
            await run_steps(build_steps, step_outputs, print_function=console.print)
        )

    if push_steps := push_steps or actions.get("push"):
        console.print("Running deployment push steps...")
        step_outputs.update(
            await run_steps(push_steps, step_outputs, print_function=console.print)
        )

    step_outputs.update(variable_overrides)

    if update_work_pool_image:
        if "build-image" not in step_outputs:
            console.print(
                "Warning: no build-image step found in the deployment build steps."
                " The work pool image will not be updated."
            )
        deploy_config["work_pool"]["job_variables"]["image"] = "{{ build-image.image }}"

    if not deploy_config.get("description"):
        deploy_config["description"] = flow.description

    deploy_config["schedules"] = _construct_schedules(
        deploy_config, step_outputs, console=console, is_interactive=is_interactive
    )

    # save deploy_config before templating
    deploy_config_before_templating = deepcopy(deploy_config)
    ## apply templating from build and push steps to the final deployment spec
    _parameter_schema = deploy_config.pop("parameter_openapi_schema")

    _schedules = deploy_config.pop("schedules")

    # Save triggers before templating to preserve event template parameters
    _triggers = deploy_config.pop("triggers", None)

    # Preserve {{ ctx.* }} placeholders during deploy-time templating.
    # These are runtime templates resolved by the worker's
    # prepare_for_flow_run() and must not be stripped here.
    deploy_config = apply_values(
        deploy_config,
        step_outputs,
        warn_on_notset=True,
        skip_prefixes=["ctx."],
    )
    deploy_config["parameter_openapi_schema"] = _parameter_schema
    deploy_config["schedules"] = _schedules

    # This initialises triggers after templating to ensure that jinja variables are resolved
    # Use the pre-templated trigger specs to preserve event template parameters like {{ event.name }}
    # while still applying templating to trigger-level fields like enabled
    if trigger_specs := _gather_deployment_trigger_definitions(
        options.get("triggers"), _triggers
    ):
        # Apply templating only to non-parameter trigger fields to preserve event templates
        templated_trigger_specs = []
        for spec in trigger_specs:
            # Save parameters before templating
            parameters = spec.pop("parameters", None)
            # Apply templating to trigger fields (e.g., enabled)
            templated_spec = apply_values(spec, step_outputs, warn_on_notset=False)
            # Restore parameters without templating
            if parameters is not None:
                templated_spec["parameters"] = parameters
            templated_trigger_specs.append(templated_spec)
        triggers = _initialize_deployment_triggers(
            deployment_name, templated_trigger_specs
        )
    else:
        triggers = []

    if isinstance(deploy_config.get("concurrency_limit"), dict):
        collision_strategy = get_from_dict(
            deploy_config, "concurrency_limit.collision_strategy"
        )
        if collision_strategy is None:
            collision_strategy = ConcurrencyLimitStrategy.ENQUEUE
        concurrency_options = {"collision_strategy": collision_strategy}
        grace_period_seconds = get_from_dict(
            deploy_config, "concurrency_limit.grace_period_seconds"
        )
        if grace_period_seconds is not None:
            concurrency_options["grace_period_seconds"] = grace_period_seconds
        deploy_config["concurrency_options"] = concurrency_options
        deploy_config["concurrency_limit"] = get_from_dict(
            deploy_config, "concurrency_limit.limit"
        )

    pull_steps = apply_values(pull_steps, step_outputs, remove_notset=False)

    deployment = RunnerDeployment(
        name=deploy_config["name"],
        flow_name=deploy_config.get("flow_name"),
        entrypoint=deploy_config.get("entrypoint"),
        work_pool_name=get_from_dict(deploy_config, "work_pool.name"),
        work_queue_name=get_from_dict(deploy_config, "work_pool.work_queue_name"),
        parameters=deploy_config.get("parameters"),
        description=deploy_config.get("description"),
        version=deploy_config.get("version") or options.get("version"),
        version_type=deploy_config.get("version_type") or options.get("version_type"),
        tags=deploy_config.get("tags"),
        concurrency_limit=deploy_config.get("concurrency_limit"),
        concurrency_options=deploy_config.get("concurrency_options"),
        paused=deploy_config.get("paused"),
        storage=_PullStepStorage(pull_steps),
        job_variables=get_from_dict(deploy_config, "work_pool.job_variables"),
    )

    deployment._set_defaults_from_flow(flow)

    deployment._parameter_openapi_schema = deploy_config["parameter_openapi_schema"]

    if deploy_config.get("enforce_parameter_schema") is not None:
        deployment.enforce_parameter_schema = deploy_config.get(
            "enforce_parameter_schema"
        )

    apply_coro = deployment.apply(schedules=deploy_config.get("schedules"))
    if TYPE_CHECKING:
        assert inspect.isawaitable(apply_coro)

    deployment_id = await apply_coro

    await _create_deployment_triggers(client, deployment_id, triggers)

    # # We want to ensure that if a user passes an empty list of SLAs, we call the
    # # apply endpoint to remove existing SLAs for the deployment.
    # # If the argument is not provided, we will not call the endpoint.
    # Import SLA helpers from the package namespace to honor test monkeypatches
    sla_specs = _gather_deployment_sla_definitions(
        options.get("sla"), deploy_config.get("sla")
    )
    if sla_specs is not None:
        slas = _initialize_deployment_slas(deployment_id, sla_specs)
        await _create_slas(client, deployment_id, slas)

    console.print(
        Panel(
            f"Deployment '{deploy_config['flow_name']}/{deploy_config['name']}'"
            f" successfully created with id '{deployment_id}'."
        ),
        style="green",
    )

    if ui_url := get_current_settings().ui_url:
        message = (
            "\nView Deployment in UI:"
            f" {ui_url}/deployments/deployment/{deployment_id}\n"
        )
        console.print(message, soft_wrap=True)

    if is_interactive() and not _deployment_already_saved_to_prefect_file(
        deploy_config_before_templating, prefect_file
    ):
        if confirm(
            (
                "Would you like to save configuration for this deployment for faster"
                " deployments in the future?"
            ),
            console=console,
        ):
            deploy_config_before_templating.update({"schedules": _schedules})
            _save_deployment_to_prefect_file(
                deploy_config_before_templating,
                build_steps=build_steps or None,
                push_steps=push_steps or None,
                # Preserve an explicit empty `pull: []` when saving so the
                # no-pull setting survives; otherwise collapse falsey pull to None.
                pull_steps=pull_steps if explicit_no_pull else (pull_steps or None),
                triggers=trigger_specs or None,
                sla=sla_specs or None,
                prefect_file=prefect_file,
            )
            console.print(
                (
                    f"\n[green]Deployment configuration saved to {prefect_file}![/]"
                    " You can now deploy using this deployment configuration"
                    " with:\n\n\t[blue]$ prefect deploy -n"
                    f" {deploy_config['name']}[/]\n\nYou can also make changes to"
                    " this deployment configuration by making changes to the"
                    " YAML file."
                ),
            )
    active_workers = []
    if work_pool_name:
        active_workers = await client.read_workers_for_work_pool(
            work_pool_name, worker_filter=WorkerFilter(status={"any_": ["ONLINE"]})
        )

    if (
        not work_pool.is_push_pool
        and not work_pool.is_managed_pool
        and not active_workers
    ):
        console.print(
            "\nTo execute flow runs from these deployments, start a worker in a"
            " separate terminal that pulls work from the"
            f" {work_pool_name!r} work pool:"
        )
        console.print(
            f"\n\t$ prefect worker start --pool {work_pool_name!r}",
            style="blue",
        )
    console.print("\nTo schedule a run for this deployment, use the following command:")
    console.print(
        (
            "\n\t$ prefect deployment run"
            f" '{deploy_config['flow_name']}/{deploy_config['name']}'\n"
        ),
        style="blue",
    )


async def _run_multi_deploy(
    deploy_configs: list[dict[str, Any]],
    actions: dict[str, Any],
    names: Optional[list[str]] = None,
    deploy_all: bool = False,
    prefect_file: Path = Path("prefect.yaml"),
    *,
    console: "Console",
    is_interactive: Callable[[], bool],
):
    deploy_configs = deepcopy(deploy_configs) if deploy_configs else []
    actions = deepcopy(actions) if actions else {}
    names = names or []

    if deploy_all:
        console.print(
            "Deploying all flows with an existing deployment configuration..."
        )
    else:
        console.print("Deploying flows with selected deployment configurations...")
    for deploy_config in deploy_configs:
        if deploy_config.get("name") is None:
            if not is_interactive():
                console.print(
                    "Discovered unnamed deployment. Skipping...", style="yellow"
                )
                continue
            console.print("Discovered unnamed deployment.", style="yellow")
            console.print_json(data=deploy_config)
            if confirm(
                "Would you like to give this deployment a name and deploy it?",
                default=True,
                console=console,
            ):
                deploy_config["name"] = prompt("Deployment name", default="default")
            else:
                console.print("Skipping unnamed deployment.", style="yellow")
                continue
        # Resolve env var templates in name for display purposes only
        resolved_name = apply_values(
            {"name": deploy_config["name"]}, os.environ, remove_notset=False
        )["name"]
        # Escape Rich markup to prevent brackets from being interpreted as style tags
        display_name = escape(str(resolved_name))
        console.print(Panel(f"Deploying {display_name}", style="blue"))
        await _run_single_deploy(
            deploy_config,
            actions,
            prefect_file=prefect_file,
            console=console,
            is_interactive=is_interactive,
        )
