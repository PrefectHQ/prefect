import datetime
import json
import sys
from typing import TYPE_CHECKING, Any
from uuid import uuid4

import pytest

import prefect.types._datetime
from prefect.client.orchestration import PrefectClient, get_client
from prefect.client.schemas.actions import ArtifactCreate
from prefect.server import models, schemas
from prefect.server.database.orm_models import Artifact
from prefect.settings import PREFECT_CLI_WRAP_LINES, temporary_settings
from prefect.testing.cli import invoke_and_assert
from prefect.utilities.asyncutils import run_sync_in_worker_thread

pytestmark = pytest.mark.clear_db

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession


@pytest.fixture(autouse=True)
def interactive_console(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr("prefect.cli._app.is_interactive", lambda: True)

    # `readchar` does not like the fake stdin provided by typer isolation so we provide
    # a version that does not require a fd to be attached
    def readchar():
        sys.stdin.flush()
        position = sys.stdin.tell()
        if not sys.stdin.read():
            print("TEST ERROR: CLI is attempting to read input but stdin is empty.")
            raise SystemExit(-2)
        else:
            sys.stdin.seek(position)
        return sys.stdin.read(1)

    monkeypatch.setattr("readchar._posix_read.readchar", readchar)


@pytest.fixture
def rendered_updated(
    monkeypatch: pytest.MonkeyPatch,
) -> list[tuple[datetime.datetime | None, str]]:
    """
    Record each `(timestamp, text)` that `human_friendly_diff` renders.

    `artifact ls` renders `updated` relative to the wall clock at render time, so
    asserting a fixed string like "now" is flaky when the CLI is slow under load.
    """
    rendered: list[tuple[datetime.datetime | None, str]] = []
    original = prefect.types._datetime.human_friendly_diff

    def recording_human_friendly_diff(
        dt: datetime.datetime | None, other: datetime.datetime | None = None
    ) -> str:
        text = original(dt, other)
        rendered.append((dt, text))
        return text

    monkeypatch.setattr(
        prefect.types._datetime, "human_friendly_diff", recording_human_friendly_diff
    )
    return rendered


@pytest.fixture
async def artifact(session: "AsyncSession"):
    artifact_schema = schemas.core.Artifact(
        key="voltaic", data={"a": 1}, type="table", description="opens many doors"
    )
    model = (
        await models.artifacts.create_artifact(
            session=session, artifact=artifact_schema
        ),
    )

    await session.commit()

    return model[0]


@pytest.fixture
async def unkeyed_artifact(session: "AsyncSession") -> Artifact:
    artifact = await models.artifacts.create_artifact(
        session=session,
        artifact=schemas.core.Artifact(type="markdown", data="Notes"),
    )
    await session.commit()
    return artifact


@pytest.fixture
async def artifact_null_field(session: "AsyncSession"):
    artifact_schema = schemas.core.Artifact(
        key="voltaic", data=1, metadata_={"description": "opens many doors"}
    )
    model = (
        await models.artifacts.create_artifact(
            session=session, artifact=artifact_schema
        ),
    )

    await session.commit()

    return model[0]


@pytest.fixture
async def artifacts(session: "AsyncSession"):
    model1 = await models.artifacts.create_artifact(
        session=session,
        artifact=schemas.core.Artifact(
            key="voltaic", data=1, description="opens many doors", type="table"
        ),
    )
    model2 = await models.artifacts.create_artifact(
        session=session,
        artifact=schemas.core.Artifact(
            key="voltaic", data=2, description="opens many doors", type="table"
        ),
    )
    model3 = await models.artifacts.create_artifact(
        session=session,
        artifact=schemas.core.Artifact(
            key="lotus", data=3, description="opens many doors", type="markdown"
        ),
    )

    await session.commit()

    return [model1, model2, model3]


def test_listing_artifacts_when_none_exist():
    invoke_and_assert(
        ["artifact", "ls"],
        expected_output_contains=["ID", "Key", "Type", "Updated"],
    )


def test_listing_artifacts_after_creating_artifacts(
    artifact: models.artifacts.Artifact,
    rendered_updated: list[tuple[datetime.datetime | None, str]],
):
    assert artifact.id is not None, "artifact id should not be None"
    assert artifact.key is not None, "artifact key should not be None"
    assert artifact.updated is not None, "artifact updated should not be None"

    result = invoke_and_assert(
        ["artifact", "ls"],
        expected_output_contains=[
            str(artifact.id),
            str(artifact.key),
            str(artifact.type),
        ],
    )
    assert [dt for dt, _ in rendered_updated] == [artifact.updated]
    assert rendered_updated[0][1] in result.stdout


def test_listing_artifacts_after_creating_artifacts_with_null_fields(
    artifact_null_field: models.artifacts.Artifact,
    rendered_updated: list[tuple[datetime.datetime | None, str]],
):
    artifact = artifact_null_field
    assert artifact.id is not None, "artifact id should not be None"
    assert artifact.key is not None, "artifact key should not be None"
    assert artifact.updated is not None, "artifact updated should not be None"

    result = invoke_and_assert(
        ["artifact", "ls"],
        expected_output_contains=[
            str(artifact.id),
            str(artifact.key),
        ],
    )
    assert [dt for dt, _ in rendered_updated] == [artifact.updated]
    assert rendered_updated[0][1] in result.stdout


def test_listing_artifacts_with_limit(
    artifacts: list[models.artifacts.Artifact],
):
    expected_output = artifacts[2].key
    invoke_and_assert(
        ["artifact", "ls", "--limit", "1"],
        expected_output_contains=expected_output,
        expected_code=0,
    )


def test_listing_artifacts_lists_only_latest_versions(
    artifacts: list[models.artifacts.Artifact],
):
    expected_output = (
        f"{artifacts[2].id}",
        f"{artifacts[1].id}",
    )

    invoke_and_assert(
        ["artifact", "ls"],
        expected_output_contains=expected_output,
        expected_output_does_not_contain=f"{artifacts[0].id}",
        expected_code=0,
    )


def test_listing_artifacts_with_all_set_to_true(
    artifacts: list[models.artifacts.Artifact],
):
    expected_output = (
        f"{artifacts[0].id}",
        f"{artifacts[1].id}",
        f"{artifacts[2].id}",
    )

    invoke_and_assert(
        ["artifact", "ls", "--all"],
        expected_output_contains=expected_output,
        expected_code=0,
    )


def test_listing_all_artifacts_with_and_without_keys(
    artifact: Artifact, unkeyed_artifact: Artifact
):
    invoke_and_assert(
        ["artifact", "ls", "--all"],
        expected_output_contains=[str(artifact.id), str(unkeyed_artifact.id)],
    )


def test_listing_artifacts_with_all_set_to_false(
    artifacts: list[models.artifacts.Artifact],
):
    expected_output = (
        f"{artifacts[2].id}",
        f"{artifacts[1].id}",
    )

    invoke_and_assert(
        ["artifact", "ls"],
        expected_output_contains=expected_output,
        expected_output_does_not_contain=f"{artifacts[0].id}",
        expected_code=0,
    )


def test_listing_artifacts_when_none_exist_output_json():
    invoke_and_assert(
        ["artifact", "ls", "-o", "json"],
        expected_output_contains=[],
        expected_code=0,
    )


def test_listing_artifacts_when_none_exist_output_something_else():
    invoke_and_assert(
        ["artifact", "ls", "-o", "xml"],
        expected_output_contains="Only 'json' output format is supported.",
        expected_code=1,
    )


def test_listing_artifacts_after_creating_artifacts_output_json(
    artifact: models.artifacts.Artifact,
):
    assert artifact.id is not None, "artifact id should not be None"
    assert artifact.key is not None, "artifact key should not be None"
    assert artifact.updated is not None, "artifact updated should not be None"

    invoke_and_assert(
        ["artifact", "ls", "-o", "json"],
        expected_output_contains=[
            str(artifact.id),
            str(artifact.key),
            str(artifact.type),
        ],
    )


def test_listing_artifacts_after_creating_artifacts_with_null_fields_output_json(
    artifact_null_field: models.artifacts.Artifact,
):
    artifact = artifact_null_field
    assert artifact.id is not None, "artifact id should not be None"
    assert artifact.key is not None, "artifact key should not be None"
    assert artifact.updated is not None, "artifact updated should not be None"

    invoke_and_assert(
        ["artifact", "ls", "-o", "json"],
        expected_output_contains=[
            str(artifact.id),
            str(artifact.key),
        ],
    )


def test_listing_artifacts_with_limit_output_json(
    artifacts: list[models.artifacts.Artifact],
):
    expected_output = artifacts[2].key
    invoke_and_assert(
        ["artifact", "ls", "--limit", "1", "-o", "json"],
        expected_output_contains=expected_output,
        expected_code=0,
    )


def test_listing_artifacts_lists_only_latest_versions_output_json(
    artifacts: list[models.artifacts.Artifact],
):
    expected_output = (
        f"{artifacts[2].id}",
        f"{artifacts[1].id}",
    )

    invoke_and_assert(
        ["artifact", "ls", "-o", "json"],
        expected_output_contains=expected_output,
        expected_output_does_not_contain=f"{artifacts[0].id}",
        expected_code=0,
    )


def test_listing_artifacts_with_all_set_to_true_output_json(
    artifacts: list[models.artifacts.Artifact],
):
    expected_output = (
        f"{artifacts[0].id}",
        f"{artifacts[1].id}",
        f"{artifacts[2].id}",
    )

    invoke_and_assert(
        ["artifact", "ls", "--all", "-o", "json"],
        expected_output_contains=expected_output,
        expected_code=0,
    )


def test_listing_artifacts_with_all_set_to_false_output_json(
    artifacts: list[models.artifacts.Artifact],
):
    expected_output = (
        f"{artifacts[2].id}",
        f"{artifacts[1].id}",
    )

    invoke_and_assert(
        ["artifact", "ls", "-o", "json"],
        expected_output_contains=expected_output,
        expected_output_does_not_contain=f"{artifacts[0].id}",
        expected_code=0,
    )


def test_inspecting_artifact_succeeds(
    artifacts: list[models.artifacts.Artifact],
):
    """
    We expect to see all versions of the artifact.
    """
    expected_output = (
        f"{artifacts[0].id}",
        f"{artifacts[0].key}",
        f"{artifacts[0].type}",
        f"{artifacts[0].description}",
        f"{artifacts[0].data}",
        f"{artifacts[1].id}",
        f"{artifacts[1].key}",
        f"{artifacts[1].type}",
        f"{artifacts[1].description}",
        f"{artifacts[1].data}",
    )

    invoke_and_assert(
        ["artifact", "inspect", str(artifacts[0].key)],
        expected_output_contains=expected_output,
        expected_code=0,
        expected_output_does_not_contain=f"{artifacts[2].id}",
    )


def test_inspecting_artifact_nonexistent_key_raises():
    invoke_and_assert(
        ["artifact", "inspect", "nonexistent_key"],
        expected_output_contains="Artifact 'nonexistent_key' not found",
        expected_code=1,
    )


def test_inspecting_artifact_with_limit(
    artifacts: list[models.artifacts.Artifact],
):
    expected_output = (
        f"{artifacts[1].key}",
        f"{artifacts[1].data}",
    )  # most recently updated
    invoke_and_assert(
        ["artifact", "inspect", str(artifacts[0].key), "--limit", "1"],
        expected_output_contains=expected_output,
        expected_output_does_not_contain=(f"{artifacts[0].id}", f"{artifacts[2].id}"),
        expected_code=0,
    )


def test_deleting_artifact_by_key_succeeds(
    artifacts: list[models.artifacts.Artifact],
):
    invoke_and_assert(
        ["artifact", "delete", str(artifacts[0].key)],
        prompts_and_responses=[
            ("Are you sure you want to delete 2 artifact(s) with key 'voltaic'?", "y"),
        ],
        expected_output_contains="Deleted 2 artifact(s) with key 'voltaic'.",
        expected_code=0,
    )


async def test_deleting_artifact_by_key_across_pages(
    prefect_client: PrefectClient,
    monkeypatch: pytest.MonkeyPatch,
):
    for i in range(5):
        await prefect_client.create_artifact(
            ArtifactCreate(
                key="voltaic", data=i, description="opens many doors", type="table"
            )
        )
    other = await prefect_client.create_artifact(
        ArtifactCreate(
            key="lotus", data="keep", description="opens many doors", type="markdown"
        )
    )

    original_read_artifacts = PrefectClient.read_artifacts

    async def paged_read_artifacts(self: PrefectClient, **kwargs: Any):
        if kwargs.get("limit") is None:
            kwargs["limit"] = 2
        return await original_read_artifacts(self, **kwargs)

    monkeypatch.setattr(PrefectClient, "read_artifacts", paged_read_artifacts)

    await run_sync_in_worker_thread(
        invoke_and_assert,
        ["artifact", "delete", "voltaic"],
        prompts_and_responses=[
            (
                "Are you sure you want to delete 5 artifact(s) with key 'voltaic'?",
                "y",
            ),
        ],
        expected_output_contains="Deleted 5 artifact(s) with key 'voltaic'.",
        expected_code=0,
    )

    remaining = await prefect_client.read_artifacts(limit=100)
    assert [a.id for a in remaining] == [other.id]


async def test_deleting_artifact_by_key_across_pages_aborted(
    prefect_client: PrefectClient,
    monkeypatch: pytest.MonkeyPatch,
):
    for i in range(5):
        await prefect_client.create_artifact(
            ArtifactCreate(
                key="voltaic", data=i, description="opens many doors", type="table"
            )
        )

    original_read_artifacts = PrefectClient.read_artifacts

    async def paged_read_artifacts(self: PrefectClient, **kwargs: Any):
        if kwargs.get("limit") is None:
            kwargs["limit"] = 2
        return await original_read_artifacts(self, **kwargs)

    monkeypatch.setattr(PrefectClient, "read_artifacts", paged_read_artifacts)

    await run_sync_in_worker_thread(
        invoke_and_assert,
        ["artifact", "delete", "voltaic"],
        prompts_and_responses=[
            (
                "Are you sure you want to delete 5 artifact(s) with key 'voltaic'?",
                "n",
            ),
        ],
        expected_output_contains="Deletion aborted.",
        expected_code=1,
    )

    remaining = await prefect_client.read_artifacts(limit=100)
    assert len(remaining) == 5


async def test_deleting_artifact_by_key_preserves_version_published_during_confirmation(
    prefect_client: PrefectClient,
    monkeypatch: pytest.MonkeyPatch,
):
    for i in range(2):
        await prefect_client.create_artifact(
            ArtifactCreate(
                key="voltaic", data=i, description="opens many doors", type="table"
            )
        )

    published_during_confirm: list[Any] = []
    prompts_seen: list[str] = []

    def confirm_and_publish(message: str, **kwargs: Any) -> bool:
        prompts_seen.append(message)
        with get_client(sync_client=True) as sync_client:
            published_during_confirm.append(
                sync_client.create_artifact(
                    ArtifactCreate(
                        key="voltaic",
                        data="published-during-confirm",
                        description="opens many doors",
                        type="table",
                    )
                )
            )
        return True

    monkeypatch.setattr("prefect.cli._prompts.confirm", confirm_and_publish)

    await run_sync_in_worker_thread(
        invoke_and_assert,
        ["artifact", "delete", "voltaic"],
        expected_output_contains="Deleted 2 artifact(s) with key 'voltaic'.",
        expected_code=0,
    )

    assert prompts_seen == [
        "Are you sure you want to delete 2 artifact(s) with key 'voltaic'?"
    ]
    assert len(published_during_confirm) == 1
    remaining = await prefect_client.read_artifacts(limit=100)
    assert [a.id for a in remaining] == [published_during_confirm[0].id]


def test_inspecting_artifact_with_json_output(
    session: "AsyncSession",
    artifacts: list[models.artifacts.Artifact],
):
    """Test artifact inspect command with JSON output flag."""
    import json

    result = invoke_and_assert(
        ["artifact", "inspect", artifacts[0].key, "--output", "json"],
        expected_code=0,
    )

    # Parse JSON output and verify it's valid JSON
    output_data = json.loads(result.stdout.strip())

    # Should be a list of artifacts
    assert isinstance(output_data, list)
    assert len(output_data) >= 1

    # Verify key fields are present in first artifact
    artifact = output_data[0]
    assert "id" in artifact
    assert "key" in artifact
    assert "type" in artifact
    assert artifact["key"] == artifacts[0].key


def test_deleting_artifact_nonexistent_key_raises():
    nonexistent_key = "nonexistent_key"
    invoke_and_assert(
        ["artifact", "delete", nonexistent_key],
        user_input="y",
        expected_output_contains=f"Artifact with key '{nonexistent_key}' not found.",
        expected_code=1,
    )


def test_deleting_artifact_by_key_without_confimation_aborts(
    artifacts: list[models.artifacts.Artifact],
):
    invoke_and_assert(
        ["artifact", "delete", str(artifacts[0].key)],
        user_input="n",
        expected_output_contains="Deletion aborted.",
        expected_code=1,
    )


def test_deleting_artifact_by_id_succeeds(
    artifacts: list[models.artifacts.Artifact],
):
    invoke_and_assert(
        ["artifact", "delete", "--id", str(artifacts[0].id)],
        user_input="y",
        expected_output_contains="Deleted artifact",
        expected_code=0,
    )


def test_deleting_artifact_nonexistent_id_raises():
    fake_artifact_id = str(uuid4())
    invoke_and_assert(
        ["artifact", "delete", "--id", fake_artifact_id],
        user_input="y",
        expected_output_contains=f"Artifact with id '{fake_artifact_id}' not found",
        expected_code=1,
    )


def test_deleting_artifact_by_id_without_confimation_aborts(
    artifacts: list[models.artifacts.Artifact],
):
    invoke_and_assert(
        ["artifact", "delete", "--id", str(artifacts[0].id)],
        user_input="n",
        expected_output_contains="Deletion aborted.",
        expected_code=1,
    )


def test_deleting_artifact_with_key_and_id_raises(
    artifacts: list[models.artifacts.Artifact],
):
    assert artifacts[1].key is not None, "artifact key should not be None"
    assert artifacts[1].id is not None, "artifact id should not be None"
    invoke_and_assert(
        ["artifact", "delete", artifacts[1].key, "--id", str(artifacts[1].id)],
        expected_output_contains=(
            "Please provide either a key or an artifact_id but not both."
        ),
        expected_code=1,
    )


def test_deleting_artifact_without_key_or_id_raises(
    artifacts: list[models.artifacts.Artifact],
):
    invoke_and_assert(
        ["artifact", "delete"],
        expected_output_contains="Please provide a key or an artifact_id.",
        expected_code=1,
    )


@pytest.fixture
async def literal_artifact(
    request: pytest.FixtureRequest, session: "AsyncSession"
) -> Artifact:
    artifact = await models.artifacts.create_artifact(
        session=session,
        artifact=schemas.core.Artifact(
            key="literal-artifact",
            type="markdown",
            data=request.param[0],
            description=request.param[1],
            metadata_=request.param[2],
        ),
    )
    await session.commit()
    return artifact


@pytest.mark.parametrize(
    "literal_artifact",
    [
        ("[red]literal[/red]", "description", {"note": "metadata"}),
        (":smile:", "description", {"note": "metadata"}),
        ("literal [/unexpected]", "description", {"note": "metadata"}),
        (
            {"nested": ["[bold]value[/bold]", ":warning:"]},
            "description",
            {"note": "metadata"},
        ),
        ("x" * 600, "description", {"note": "metadata"}),
        ('café 日本語\n\t"\\', "description", {"note": "metadata"}),
        (
            "plain",
            "[bold]description[/bold] :smile:",
            {"note": "[red]metadata[/red] :warning:"},
        ),
    ],
    indirect=True,
)
@pytest.mark.parametrize(
    "command", [["ls"], ["ls", "--all"], ["inspect", "literal-artifact"]]
)
def test_artifact_json_preserves_literal_content(
    literal_artifact: Artifact, command: list[str]
):
    with temporary_settings(updates={PREFECT_CLI_WRAP_LINES: True}):
        result = invoke_and_assert(
            ["artifact", *command, "--output", "json"], expected_code=0
        )
    output = json.loads(result.stdout)
    assert len(output) == 1
    assert output[0]["data"] == literal_artifact.data
    assert output[0]["description"] == literal_artifact.description
    assert output[0]["metadata_"] == literal_artifact.metadata_
