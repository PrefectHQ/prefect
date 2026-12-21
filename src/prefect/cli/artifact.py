"""
Artifact command — native cyclopts implementation.

Inspect and delete artifacts.
"""

from typing import Annotated, Optional
from uuid import UUID

import cyclopts

import prefect.cli._app as _cli
from prefect.cli._utilities import (
    exit_with_error,
    exit_with_success,
    format_json,
    print_verbatim,
    with_cli_exception_handling,
)

artifact_app: cyclopts.App = cyclopts.App(
    name="artifact",
    help="Inspect and delete artifacts.",
    version_flags=[],
    help_flags=["--help"],
)


@artifact_app.command(name="ls")
@with_cli_exception_handling
async def list_artifacts(
    *,
    limit: Annotated[
        int,
        cyclopts.Parameter(
            "--limit",
            help="The maximum number of artifacts to return.",
            validator=cyclopts.validators.Number(gte=0),
        ),
    ] = 100,
    all: Annotated[
        bool,
        cyclopts.Parameter(
            "--all",
            alias="-a",
            help="Whether or not to only return the latest version of each artifact.",
        ),
    ] = False,
    output: Annotated[
        Optional[str],
        cyclopts.Parameter(
            "--output",
            alias="-o",
            help="Specify an output format. Currently supports: json",
        ),
    ] = None,
):
    """List artifacts."""
    from rich.table import Table

    from prefect.client.orchestration import get_client
    from prefect.client.schemas.sorting import ArtifactCollectionSort, ArtifactSort
    from prefect.types._datetime import human_friendly_diff

    if output and output.lower() != "json":
        exit_with_error("Only 'json' output format is supported.")

    async with get_client() as client:
        if all:
            artifacts = await client.read_artifacts(
                sort=ArtifactSort.KEY_ASC,
                limit=limit,
            )
        else:
            artifacts = await client.read_latest_artifacts(
                sort=ArtifactCollectionSort.KEY_ASC,
                limit=limit,
            )

    if output and output.lower() == "json":
        artifacts_json = [artifact.model_dump(mode="json") for artifact in artifacts]
        json_output = format_json(artifacts_json)
        print_verbatim(json_output)
    else:
        table = Table(
            title="Artifacts",
            caption="List Artifacts using `prefect artifact ls`",
            show_header=True,
        )

        table.add_column("ID", justify="right", style="cyan", no_wrap=True)
        table.add_column("Key", style="blue", no_wrap=True)
        table.add_column("Type", style="blue", no_wrap=True)
        table.add_column("Updated", style="blue", no_wrap=True)

        for artifact in sorted(artifacts, key=lambda x: x.key):
            updated = human_friendly_diff(artifact.updated) if artifact.updated else ""
            table.add_row(
                str(artifact.id if all else artifact.latest_id),
                artifact.key,
                artifact.type,
                updated,
            )

        _cli.console.print(table)


@artifact_app.command(name="inspect")
@with_cli_exception_handling
async def inspect(
    key: str,
    *,
    limit: Annotated[
        int,
        cyclopts.Parameter(
            "--limit",
            help="The maximum number of artifacts to return.",
            validator=cyclopts.validators.Number(gte=0),
        ),
    ] = 10,
    output: Annotated[
        Optional[str],
        cyclopts.Parameter(
            "--output",
            alias="-o",
            help="Specify an output format. Currently supports: json",
        ),
    ] = None,
):
    """View details about an artifact.

    Examples:
        `$ prefect artifact inspect "my-artifact" --output json`

        ```json
        [
          {
            "id": "ba1d67be-0bd7-452e-8110-247fe5e6d8cc",
            "created": "2023-03-21T21:40:09.895910+00:00",
            "updated": "2023-03-21T21:40:09.895910+00:00",
            "key": "my-artifact",
            "type": "markdown",
            "description": null,
            "data": "my markdown",
            "metadata_": null,
            "flow_run_id": "8dc54b6f-6e24-4586-a05c-e98c6490cb98",
            "task_run_id": null
          },
          {
            "id": "57f235b5-2576-45a5-bd93-c829c2900966",
            "created": "2023-03-27T23:16:15.536434+00:00",
            "updated": "2023-03-27T23:16:15.536434+00:00",
            "key": "my-artifact",
            "type": "markdown",
            "description": "my-artifact-description",
            "data": "my markdown",
            "metadata_": null,
            "flow_run_id": "ffa91051-f249-48c1-ae0f-4754fcb7eb29",
            "task_run_id": null
          }
        ]
        ```
    """
    from rich.pretty import Pretty

    from prefect.client.orchestration import get_client
    from prefect.client.schemas.filters import ArtifactFilter, ArtifactFilterKey
    from prefect.client.schemas.sorting import ArtifactSort

    if output and output.lower() != "json":
        exit_with_error("Only 'json' output format is supported.")

    async with get_client() as client:
        artifacts = await client.read_artifacts(
            limit=limit,
            sort=ArtifactSort.UPDATED_DESC,
            artifact_filter=ArtifactFilter(key=ArtifactFilterKey(any_=[key])),
        )
        if not artifacts:
            exit_with_error(f"Artifact {key!r} not found.")

        artifacts_json = [a.model_dump(mode="json") for a in artifacts]

        if output and output.lower() == "json":
            json_output = format_json(artifacts_json)
            print_verbatim(json_output)
        else:
            _cli.console.print(Pretty(artifacts_json))


@artifact_app.command(name="delete")
@with_cli_exception_handling
async def delete(
    key: Annotated[
        Optional[str],
        cyclopts.Parameter(help="The key of the artifact to delete."),
    ] = None,
    *,
    artifact_id: Annotated[
        Optional[UUID],
        cyclopts.Parameter("--id", help="The ID of the artifact to delete."),
    ] = None,
):
    """Delete an artifact.

    Examples:
        ```bash
        $ prefect artifact delete "my-artifact"
        ```
    """
    from prefect.cli._prompts import confirm
    from prefect.client.orchestration import get_client
    from prefect.client.schemas.filters import ArtifactFilter, ArtifactFilterKey
    from prefect.exceptions import ObjectNotFound

    if key and artifact_id:
        exit_with_error("Please provide either a key or an artifact_id but not both.")

    async with get_client() as client:
        if artifact_id is not None:
            try:
                if _cli.is_interactive() and not confirm(
                    (
                        "Are you sure you want to delete artifact with id"
                        f" {str(artifact_id)!r}?"
                    ),
                    default=False,
                    console=_cli.console,
                ):
                    exit_with_error("Deletion aborted.")

                await client.delete_artifact(artifact_id)
                exit_with_success(f"Deleted artifact with id {str(artifact_id)!r}.")
            except ObjectNotFound:
                exit_with_error(f"Artifact with id {str(artifact_id)!r} not found!")

        elif key is not None:
            artifact_filter = ArtifactFilter(key=ArtifactFilterKey(any_=[key]))
            total = 0
            while page := await client.read_artifacts(
                artifact_filter=artifact_filter,
                offset=total,
            ):
                total += len(page)

            if total == 0:
                exit_with_error(
                    f"Artifact with key {key!r} not found. You can also specify an"
                    " artifact id with the --id flag."
                )

            if _cli.is_interactive() and not confirm(
                (
                    f"Are you sure you want to delete {total} artifact(s) with"
                    f" key {key!r}?"
                ),
                default=False,
                console=_cli.console,
            ):
                exit_with_error("Deletion aborted.")

            # Always read from the start: deleting shifts later pages.
            deleted = 0
            while page := await client.read_artifacts(
                artifact_filter=artifact_filter,
            ):
                for a in page:
                    await client.delete_artifact(a.id)
                deleted += len(page)

            exit_with_success(f"Deleted {deleted} artifact(s) with key {key!r}.")

        else:
            exit_with_error("Please provide a key or an artifact_id.")
