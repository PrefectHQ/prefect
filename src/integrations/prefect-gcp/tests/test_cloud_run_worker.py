from __future__ import annotations

import ssl
import uuid
from unittest import mock
from unittest.mock import Mock

import googleapiclient.errors
import pydantic
import pytest
from prefect_gcp.credentials import GcpCredentials
from prefect_gcp.models.cloud_run_v2 import SecretKeySelector
from prefect_gcp.utilities import Execution, slugify_name
from prefect_gcp.workers.cloud_run import (
    CloudRunWorker,
    CloudRunWorkerJobConfiguration,
    CloudRunWorkerResult,
)

from prefect.client.schemas.objects import FlowRun
from prefect.exceptions import InfrastructureNotFound
from prefect.logging.loggers import PrefectLogAdapter
from prefect.server.schemas.actions import DeploymentCreate
from prefect.utilities.dockerutils import get_prefect_image_name
from prefect.utilities.schema_tools.validation import (
    ValidationError as PrefectValidationError,
)


@pytest.fixture(autouse=True)
def mock_credentials(gcp_credentials):
    yield


@pytest.fixture
def jobs_body():
    return {
        "apiVersion": "run.googleapis.com/v1",
        "kind": "Job",
        "metadata": {
            "annotations": {
                # See: https://cloud.google.com/run/docs/troubleshooting#launch-stage-validation  # noqa
                "run.googleapis.com/launch-stage": "BETA",
            },
        },
        "spec": {  # JobSpec
            "template": {  # ExecutionTemplateSpec
                "spec": {  # ExecutionSpec
                    "template": {  # TaskTemplateSpec
                        "spec": {"containers": [{}]},  # TaskSpec
                    },
                },
            },
        },
    }


@pytest.fixture
def flow_run():
    return FlowRun(flow_id=uuid.uuid4(), name="my-flow-run-name")


@pytest.fixture
def cloud_run_worker_job_config(service_account_info, jobs_body):
    return CloudRunWorkerJobConfiguration(
        name="my-job-name",
        region="middle-earth2",
        job_body=jobs_body,
        credentials=GcpCredentials(service_account_info=service_account_info),
    )


@pytest.fixture
def cloud_run_worker_job_config_noncompliant_name(service_account_info, jobs_body):
    return CloudRunWorkerJobConfiguration(
        name="MY_JOB_NAME",
        region="middle-earth2",
        job_body=jobs_body,
        credentials=GcpCredentials(service_account_info=service_account_info),
    )


class TestCloudRunWorkerJobConfiguration:
    def test_job_name(self, cloud_run_worker_job_config):
        cloud_run_worker_job_config.job_body["metadata"]["name"] = "my-job-name"
        assert cloud_run_worker_job_config.job_name == "my-job-name"

    def test_job_name_is_slug(self, cloud_run_worker_job_config_noncompliant_name):
        cloud_run_worker_job_config_noncompliant_name._populate_name_if_not_present()
        assert cloud_run_worker_job_config_noncompliant_name.job_name[
            :-33
        ] == slugify_name("MY_JOB_NAME")

    def test_populate_envs(
        self,
        cloud_run_worker_job_config,
    ):
        container = cloud_run_worker_job_config.job_body["spec"]["template"]["spec"][
            "template"
        ]["spec"]["containers"][0]

        assert "env" not in container
        assert cloud_run_worker_job_config.env == {}
        cloud_run_worker_job_config.env = {"a": "b"}

        cloud_run_worker_job_config._populate_envs()

        assert "env" in container
        assert len(container["env"]) == 1
        assert container["env"][0]["name"] == "a"
        assert container["env"][0]["value"] == "b"

    def test_populate_envs_with_prefect_api_key_secret(
        self,
        cloud_run_worker_job_config,
    ):
        container = cloud_run_worker_job_config.job_body["spec"]["template"]["spec"][
            "template"
        ]["spec"]["containers"][0]

        # Set up environment with API key
        cloud_run_worker_job_config.env = {
            "PREFECT_API_KEY": "test-api-key",
            "OTHER_VAR": "other-value",
        }
        cloud_run_worker_job_config.prefect_api_key_secret = SecretKeySelector(
            secret="my-secret", version="latest"
        )

        cloud_run_worker_job_config._populate_envs()

        assert "env" in container
        assert len(container["env"]) == 2

        # Should have OTHER_VAR as regular env var
        regular_env = [env for env in container["env"] if env["name"] == "OTHER_VAR"][0]
        assert regular_env["value"] == "other-value"

        # Should have PREFECT_API_KEY as secret
        secret_env = [
            env for env in container["env"] if env["name"] == "PREFECT_API_KEY"
        ][0]
        assert "value" not in secret_env  # Should not have plaintext value
        assert "valueFrom" in secret_env
        assert secret_env["valueFrom"]["secretKeyRef"]["name"] == "my-secret"
        assert secret_env["valueFrom"]["secretKeyRef"]["key"] == "latest"

    def test_populate_envs_with_prefect_api_auth_string_secret(
        self,
        cloud_run_worker_job_config,
    ):
        container = cloud_run_worker_job_config.job_body["spec"]["template"]["spec"][
            "template"
        ]["spec"]["containers"][0]

        # Set up environment with auth string
        cloud_run_worker_job_config.env = {
            "PREFECT_API_AUTH_STRING": "test-auth-string",
            "OTHER_VAR": "other-value",
        }
        cloud_run_worker_job_config.prefect_api_auth_string_secret = SecretKeySelector(
            secret="my-auth-secret", version="latest"
        )

        cloud_run_worker_job_config._populate_envs()

        assert "env" in container
        assert len(container["env"]) == 2

        # Should have OTHER_VAR as regular env var
        regular_env = [env for env in container["env"] if env["name"] == "OTHER_VAR"][0]
        assert regular_env["value"] == "other-value"

        # Should have PREFECT_API_AUTH_STRING as secret
        secret_env = [
            env for env in container["env"] if env["name"] == "PREFECT_API_AUTH_STRING"
        ][0]
        assert "value" not in secret_env  # Should not have plaintext value
        assert "valueFrom" in secret_env
        assert secret_env["valueFrom"]["secretKeyRef"]["name"] == "my-auth-secret"
        assert secret_env["valueFrom"]["secretKeyRef"]["key"] == "latest"

    def test_populate_envs_with_both_secrets(
        self,
        cloud_run_worker_job_config,
    ):
        container = cloud_run_worker_job_config.job_body["spec"]["template"]["spec"][
            "template"
        ]["spec"]["containers"][0]

        # Set up environment with both API key and auth string
        cloud_run_worker_job_config.env = {
            "PREFECT_API_KEY": "test-api-key",
            "PREFECT_API_AUTH_STRING": "test-auth-string",
            "OTHER_VAR": "other-value",
        }
        cloud_run_worker_job_config.prefect_api_key_secret = SecretKeySelector(
            secret="my-secret", version="latest"
        )
        cloud_run_worker_job_config.prefect_api_auth_string_secret = SecretKeySelector(
            secret="my-auth-secret", version="latest"
        )

        cloud_run_worker_job_config._populate_envs()

        assert "env" in container
        assert len(container["env"]) == 3

        # Should have OTHER_VAR as regular env var
        regular_env = [env for env in container["env"] if env["name"] == "OTHER_VAR"][0]
        assert regular_env["value"] == "other-value"

        # Should have PREFECT_API_KEY as secret
        api_key_env = [
            env for env in container["env"] if env["name"] == "PREFECT_API_KEY"
        ][0]
        assert "value" not in api_key_env
        assert api_key_env["valueFrom"]["secretKeyRef"]["name"] == "my-secret"
        assert api_key_env["valueFrom"]["secretKeyRef"]["key"] == "latest"

        # Should have PREFECT_API_AUTH_STRING as secret
        auth_string_env = [
            env for env in container["env"] if env["name"] == "PREFECT_API_AUTH_STRING"
        ][0]
        assert "value" not in auth_string_env
        assert auth_string_env["valueFrom"]["secretKeyRef"]["name"] == "my-auth-secret"
        assert auth_string_env["valueFrom"]["secretKeyRef"]["key"] == "latest"

    def test_populate_envs_with_secret_but_no_env_var(
        self,
        cloud_run_worker_job_config,
    ):
        """Test that secret is added even when the corresponding env var doesn't exist"""
        container = cloud_run_worker_job_config.job_body["spec"]["template"]["spec"][
            "template"
        ]["spec"]["containers"][0]

        # No PREFECT_API_KEY in env, but secret is configured
        cloud_run_worker_job_config.env = {"OTHER_VAR": "other-value"}
        cloud_run_worker_job_config.prefect_api_key_secret = SecretKeySelector(
            secret="my-secret", version="latest"
        )

        cloud_run_worker_job_config._populate_envs()

        assert "env" in container
        assert len(container["env"]) == 2

        # Should have PREFECT_API_KEY from secret
        secret_env = [
            env for env in container["env"] if env["name"] == "PREFECT_API_KEY"
        ][0]
        assert secret_env["valueFrom"]["secretKeyRef"]["name"] == "my-secret"
        assert secret_env["valueFrom"]["secretKeyRef"]["key"] == "latest"

    def test_populate_envs_no_warning_when_secrets_configured(
        self, cloud_run_worker_job_config, caplog
    ):
        """Test that no warnings are logged when secrets are properly configured"""
        # Set up environment with both plaintext and secret
        cloud_run_worker_job_config.env = {
            "PREFECT_API_KEY": "test-api-key",
            "PREFECT_API_AUTH_STRING": "test-auth-string",
            "OTHER_VAR": "other-value",
        }
        cloud_run_worker_job_config.prefect_api_key_secret = SecretKeySelector(
            secret="my-secret", version="latest"
        )
        cloud_run_worker_job_config.prefect_api_auth_string_secret = SecretKeySelector(
            secret="my-auth-secret", version="latest"
        )

        with caplog.at_level("WARNING"):
            cloud_run_worker_job_config._populate_envs()

        # Check that no warnings were logged since secrets are configured
        assert len(caplog.records) == 0

    def test_populate_envs_logs_warning_when_plaintext_without_secret(
        self, cloud_run_worker_job_config, caplog, flow_run
    ):
        """Test that warnings are logged when plaintext credentials are provided without secrets"""
        # Set up environment with plaintext credentials but no secrets
        cloud_run_worker_job_config.env = {
            "PREFECT_API_KEY": "test-api-key",
            "PREFECT_API_AUTH_STRING": "test-auth-string",
            "OTHER_VAR": "other-value",
        }
        # No secrets configured
        cloud_run_worker_job_config.prefect_api_key_secret = None
        cloud_run_worker_job_config.prefect_api_auth_string_secret = None

        cloud_run_worker_job_config.prepare_for_flow_run(
            flow_run=flow_run,
        )

        assert (
            "PREFECT_API_KEY is provided as a plaintext environment variable"
            in caplog.text
        )
        assert (
            "PREFECT_API_AUTH_STRING is provided as a plaintext environment variable"
            in caplog.text
        )
        assert (
            "consider providing it as a secret using 'prefect_api_key_secret' in your base job template"
            in caplog.text
        )
        assert (
            "consider providing it as a secret using 'prefect_api_auth_string_secret' in your base job template"
            in caplog.text
        )

    def test_populate_image_if_not_present(self, cloud_run_worker_job_config):
        cloud_run_worker_job_config._populate_image_if_not_present()

        assert (
            cloud_run_worker_job_config.job_body["spec"]["template"]["spec"][
                "template"
            ]["spec"]["containers"][0]["image"]
            == f"docker.io/{get_prefect_image_name()}"
        )

    def test_populate_image_doesnt_overwrite(self, cloud_run_worker_job_config):
        image = "my-first-image"
        container = cloud_run_worker_job_config.job_body["spec"]["template"]["spec"][
            "template"
        ]["spec"]["containers"][0]
        container["image"] = image

        cloud_run_worker_job_config._populate_image_if_not_present()

        assert container["image"] == image

    def test_populate_name_if_not_present(self, cloud_run_worker_job_config):
        metadata = cloud_run_worker_job_config.job_body["metadata"]

        assert "name" not in metadata

        cloud_run_worker_job_config._populate_name_if_not_present()

        assert "name" in metadata
        assert metadata["name"][:-33] == cloud_run_worker_job_config.name

    def test_job_name_different_after_retry(self, cloud_run_worker_job_config):
        metadata = cloud_run_worker_job_config.job_body["metadata"]

        assert "name" not in metadata

        cloud_run_worker_job_config._populate_name_if_not_present()
        job_name_1 = metadata.pop("name")

        cloud_run_worker_job_config._populate_name_if_not_present()
        job_name_2 = metadata.pop("name")

        assert job_name_1[:-33] == job_name_2[:-33]
        assert job_name_1 != job_name_2

    def test_populate_or_format_command_doesnt_exist(self, cloud_run_worker_job_config):
        container = cloud_run_worker_job_config.job_body["spec"]["template"]["spec"][
            "template"
        ]["spec"]["containers"][0]

        assert "command" not in container

        cloud_run_worker_job_config._populate_or_format_command()

        assert "command" in container
        assert container["command"] == ["prefect", "flow-run", "execute"]

    def test_populate_or_format_command_already_exists(
        self, cloud_run_worker_job_config
    ):
        command = "my command and args"
        container = cloud_run_worker_job_config.job_body["spec"]["template"]["spec"][
            "template"
        ]["spec"]["containers"][0]
        container["command"] = command

        cloud_run_worker_job_config._populate_or_format_command()

        assert "command" in container
        assert container["command"] == command.split()

    def test_format_args_if_present(self, cloud_run_worker_job_config):
        args = "my args"
        container = cloud_run_worker_job_config.job_body["spec"]["template"]["spec"][
            "template"
        ]["spec"]["containers"][0]
        container["args"] = args

        cloud_run_worker_job_config._format_args_if_present()

        assert "args" in container
        assert container["args"] == args.split()

    def test_format_args_if_present_no_args(self, cloud_run_worker_job_config):
        container = cloud_run_worker_job_config.job_body["spec"]["template"]["spec"][
            "template"
        ]["spec"]["containers"][0]
        assert "args" not in container

        cloud_run_worker_job_config._format_args_if_present()

        assert "args" not in container

    def test_populate_name_doesnt_overwrite(
        self, cloud_run_worker_job_config, flow_run
    ):
        name = "my-name"
        metadata = cloud_run_worker_job_config.job_body["metadata"]
        metadata["name"] = name

        cloud_run_worker_job_config._populate_name_if_not_present()

        assert "name" in metadata
        assert metadata["name"] != flow_run.name
        assert metadata["name"] == name

    async def test_validates_against_an_empty_job_body(self):
        template = CloudRunWorker.get_default_base_job_template()
        template["job_configuration"]["job_body"] = {}
        template["job_configuration"]["region"] = "test-region1"

        with pytest.raises(pydantic.ValidationError) as excinfo:
            await CloudRunWorkerJobConfiguration.from_template_and_values(template, {})

        assert len(err := excinfo.value.errors()) == 1
        assert err[0]["loc"] == ("job_body",)
        assert "Value error, Job is missing required attributes" in err[0]["msg"]
        assert all(
            key in err[0]["msg"]
            for key in ["/apiVersion", "/kind", "/metadata", "/spec"]
        )

    async def test_validates_for_a_job_body_missing_deeper_attributes(self):
        template = CloudRunWorker.get_default_base_job_template()
        template["job_configuration"]["job_body"] = {
            "apiVersion": "run.googleapis.com/v1",
            "kind": "Job",
            "metadata": {},
            "spec": {"template": {"spec": {"template": {"spec": {}}}}},
        }
        template["job_configuration"]["region"] = "test-region1"

        with pytest.raises(pydantic.ValidationError) as excinfo:
            await CloudRunWorkerJobConfiguration.from_template_and_values(template, {})

        assert len(err := excinfo.value.errors()) == 1
        assert err[0]["loc"] == ("job_body",)
        assert "Job is missing required attributes" in err[0]["msg"]
        assert "/metadata/annotations" in err[0]["msg"]
        assert "/spec/template/spec/template/spec/containers" in err[0]["msg"]

    async def test_validates_for_a_job_with_incompatible_values(self):
        """We should give a human-friendly error when the user provides a custom Job
        manifest that is attempting to change required values."""
        template = CloudRunWorker.get_default_base_job_template()
        template["job_configuration"]["region"] = "test-region1"
        template["job_configuration"]["job_body"] = {
            "apiVersion": "v1",
            "kind": "NOTAJOB",
            "metadata": {
                "annotations": {
                    "run.googleapis.com/launch-stage": "NOTABETA",
                },
            },
            "spec": {  # JobSpec
                "template": {  # ExecutionTemplateSpec
                    "spec": {  # ExecutionSpec
                        "template": {  # TaskTemplateSpec
                            "spec": {"containers": [{}]},  # TaskSpec
                        },
                    },
                },
            },
        }

        with pytest.raises(pydantic.ValidationError) as excinfo:
            await CloudRunWorkerJobConfiguration.from_template_and_values(template, {})

        assert len(err := excinfo.value.errors()) == 1
        assert err[0]["loc"] == ("job_body",)
        assert "/apiVersion must have value 'run.googleapis.com/v1'" in err[0]["msg"]
        assert "/kind must have value 'Job'" in err[0]["msg"]
        assert (
            "/metadata/annotations/run.googleapis.com~1launch-stage must have value 'BETA'"
            in err[0]["msg"]
        )


class TestCloudRunWorkerLabels:
    def test_prepare_for_flow_run_populates_labels(
        self, cloud_run_worker_job_config, flow_run
    ):
        cloud_run_worker_job_config.prepare_for_flow_run(flow_run, None, None)

        labels = cloud_run_worker_job_config.job_body["metadata"]["labels"]
        assert "prefect-io-flow-run-id" in labels
        assert labels["prefect-io-flow-run-id"] == str(flow_run.id)
        assert "prefect-io-flow-run-name" in labels
        assert labels["prefect-io-flow-run-name"] == "my-flow-run-name"
        assert "prefect-io-version" in labels
        # Execution template also gets labels
        exec_labels = cloud_run_worker_job_config.job_body["spec"]["template"][
            "metadata"
        ]["labels"]
        assert exec_labels == labels

    def test_populate_labels_preserves_existing(self, cloud_run_worker_job_config):
        cloud_run_worker_job_config.job_body["metadata"]["labels"] = {
            "my-custom-label": "my-value"
        }
        cloud_run_worker_job_config.labels = {
            "prefect.io/flow-run-id": "abc-123",
        }

        cloud_run_worker_job_config._populate_labels()

        labels = cloud_run_worker_job_config.job_body["metadata"]["labels"]
        assert labels["my-custom-label"] == "my-value"
        assert labels["prefect-io-flow-run-id"] == "abc-123"

    def test_populate_labels_existing_take_precedence(
        self, cloud_run_worker_job_config
    ):
        cloud_run_worker_job_config.job_body["metadata"]["labels"] = {
            "prefect-io-flow-run-id": "override"
        }
        cloud_run_worker_job_config.labels = {
            "prefect.io/flow-run-id": "from-prefect",
        }

        cloud_run_worker_job_config._populate_labels()

        labels = cloud_run_worker_job_config.job_body["metadata"]["labels"]
        assert labels["prefect-io-flow-run-id"] == "override"

    def test_populate_labels_replaces_stale_on_re_prepare(
        self, cloud_run_worker_job_config
    ):
        """Labels from a previous prepare call should be replaced, not preserved."""
        cloud_run_worker_job_config.job_body["metadata"]["labels"] = {
            "my-custom-label": "keep-me"
        }

        # First prepare
        cloud_run_worker_job_config.labels = {
            "prefect.io/flow-run-id": "run-1",
        }
        cloud_run_worker_job_config._populate_labels()
        assert (
            cloud_run_worker_job_config.job_body["metadata"]["labels"][
                "prefect-io-flow-run-id"
            ]
            == "run-1"
        )

        # Second prepare with new run
        cloud_run_worker_job_config.labels = {
            "prefect.io/flow-run-id": "run-2",
        }
        cloud_run_worker_job_config._populate_labels()

        labels = cloud_run_worker_job_config.job_body["metadata"]["labels"]
        assert labels["prefect-io-flow-run-id"] == "run-2"
        assert labels["my-custom-label"] == "keep-me"

    def test_populate_labels_preserves_existing_exec_template_labels(
        self, cloud_run_worker_job_config
    ):
        """Labels already on the execution template are not overwritten."""
        cloud_run_worker_job_config.job_body["spec"]["template"].setdefault(
            "metadata", {}
        )["labels"] = {"exec-only-label": "keep-me"}
        cloud_run_worker_job_config.labels = {
            "prefect.io/flow-run-id": "abc-123",
        }

        cloud_run_worker_job_config._populate_labels()

        exec_labels = cloud_run_worker_job_config.job_body["spec"]["template"][
            "metadata"
        ]["labels"]
        assert exec_labels["exec-only-label"] == "keep-me"
        assert exec_labels["prefect-io-flow-run-id"] == "abc-123"

    def test_exec_template_labels_capped_at_64(self, cloud_run_worker_job_config):
        """Execution-template labels must not exceed the 64-label limit."""
        cloud_run_worker_job_config.job_body["spec"]["template"].setdefault(
            "metadata", {}
        )["labels"] = {f"exec-{i}": "v" for i in range(60)}
        cloud_run_worker_job_config.labels = {
            f"prefect.io/label-{i}": "v" for i in range(10)
        }

        cloud_run_worker_job_config._populate_labels()

        exec_labels = cloud_run_worker_job_config.job_body["spec"]["template"][
            "metadata"
        ]["labels"]
        assert len(exec_labels) <= 64
        for i in range(60):
            assert f"exec-{i}" in exec_labels

    def test_exec_template_stale_labels_replaced_on_re_prepare(
        self, cloud_run_worker_job_config
    ):
        """Stale Prefect labels on the exec template are replaced on re-prepare."""
        cloud_run_worker_job_config.job_body["spec"]["template"].setdefault(
            "metadata", {}
        )["labels"] = {"exec-only": "keep"}

        cloud_run_worker_job_config.labels = {
            "prefect.io/flow-run-id": "run-1",
        }
        cloud_run_worker_job_config._populate_labels()

        cloud_run_worker_job_config.labels = {
            "prefect.io/flow-run-id": "run-2",
        }
        cloud_run_worker_job_config._populate_labels()

        exec_labels = cloud_run_worker_job_config.job_body["spec"]["template"][
            "metadata"
        ]["labels"]
        assert exec_labels["prefect-io-flow-run-id"] == "run-2"
        assert exec_labels["exec-only"] == "keep"

    def test_user_exec_label_colliding_with_prefect_key_survives_re_prepare(
        self, cloud_run_worker_job_config
    ):
        """A user-defined exec-template label whose key collides with a
        Prefect label must not be dropped on subsequent prepares."""
        cloud_run_worker_job_config.job_body["spec"]["template"].setdefault(
            "metadata", {}
        )["labels"] = {"prefect-io-flow-run-id": "user-override"}

        # First prepare — user value should win on exec template
        cloud_run_worker_job_config.labels = {
            "prefect.io/flow-run-id": "run-1",
        }
        cloud_run_worker_job_config._populate_labels()
        exec_labels = cloud_run_worker_job_config.job_body["spec"]["template"][
            "metadata"
        ]["labels"]
        assert exec_labels["prefect-io-flow-run-id"] == "user-override"

        # Second prepare — user value should still win
        cloud_run_worker_job_config.labels = {
            "prefect.io/flow-run-id": "run-2",
        }
        cloud_run_worker_job_config._populate_labels()
        exec_labels = cloud_run_worker_job_config.job_body["spec"]["template"][
            "metadata"
        ]["labels"]
        assert exec_labels["prefect-io-flow-run-id"] == "user-override"


class TestCloudRunWorkerValidConfiguration:
    @pytest.mark.parametrize("cpu", ["1", "100", "100m", "1500m"])
    def test_invalid_cpu_string(self, cpu):
        deployment = DeploymentCreate(
            name="my-deployment",
            flow_id=uuid.uuid4(),
            job_variables={"region": "test-region1", "cpu": cpu},
        )
        with pytest.raises(PrefectValidationError) as exc:
            deployment.check_valid_configuration(
                CloudRunWorker.get_default_base_job_template()
            )

        assert f"'{cpu}' does not match '^(\\\\d*000)m$'" in str(exc.value)

    @pytest.mark.parametrize("cpu", ["1000m", "2000m", "3000m"])
    def test_valid_cpu_string(self, cpu):
        deployment = DeploymentCreate(
            name="my-deployment",
            flow_id=uuid.uuid4(),
            job_variables={"region": "test-region1", "cpu": cpu},
        )
        deployment.check_valid_configuration(
            CloudRunWorker.get_default_base_job_template()
        )

    @pytest.mark.parametrize("memory", ["1", "100", "100Gigs"])
    def test_invalid_memory_string(self, memory):
        deployment = DeploymentCreate(
            name="my-deployment",
            flow_id=uuid.uuid4(),
            job_variables={"region": "test-region1", "memory": memory},
        )
        with pytest.raises(PrefectValidationError) as exc:
            deployment.check_valid_configuration(
                CloudRunWorker.get_default_base_job_template()
            )
        assert f"'{memory}' does not match '^\\\\d+(?:G|Gi|M|Mi)$'" in str(exc.value)

    @pytest.mark.parametrize("memory", ["512G", "512Gi", "512M", "512Mi"])
    def test_valid_memory_string(self, memory):
        deployment = DeploymentCreate(
            name="my-deployment",
            flow_id=uuid.uuid4(),
            job_variables={"region": "test-region1", "memory": memory},
        )
        deployment.check_valid_configuration(
            CloudRunWorker.get_default_base_job_template()
        )


executions_return_value = {
    "metadata": {"name": "test-name", "namespace": "test-namespace"},
    "spec": {"MySpec": "spec"},
    "status": {"logUri": "test-log-uri"},
}

jobs_return_value = {
    "metadata": {"name": "Test", "namespace": "test-namespace"},
    "spec": {"MySpec": "spec"},
    "status": {
        "conditions": [{"type": "Ready", "dog": "cat"}],
        "latestCreatedExecution": {"puppy": "kitty"},
    },
}


@pytest.fixture
def mock_client(monkeypatch, mock_credentials):
    m = Mock(name="MockClient")

    def mock_enter(m, *args, **kwargs):
        return m

    def mock_exit(m, *args, **kwargs):
        pass

    m.__enter__ = mock_enter
    m.__exit__ = mock_exit

    def get_mock_client(*args, **kwargs):
        return m

    monkeypatch.setattr(
        "prefect_gcp.workers.cloud_run.CloudRunWorker._get_client",
        get_mock_client,
    )

    return m


class MockExecution(Mock):
    call_count = 0

    def __init__(self, succeeded=False, *args, **kwargs):
        super().__init__()
        self.log_uri = "test_uri"
        self._succeeded = succeeded

    def is_running(self):
        MockExecution.call_count += 1

        if self.call_count > 2:
            return False
        return True

    def condition_after_completion(self):
        return {"message": "test"}

    def succeeded(self):
        return self._succeeded

    @classmethod
    def get(cls, *args, **kwargs):
        return cls()


def list_mock_calls(mock_client, assigned_calls=0):
    calls = []
    for call in mock_client.mock_calls:
        # mock `call.jobs().get()` results in two calls: `call.jobs()` and
        # `call.jobs().get()`, so we want to remove the first, smaller
        # call.
        if len(str(call).split(".")) > 2:
            calls.append(str(call))
    # assigning a return value to a call results in initial
    # mock calls which are not actually made
    actual_calls = calls[assigned_calls:]

    return actual_calls


class TestCloudRunWorker:
    job_ready = {
        "metadata": {"name": "Test", "namespace": "test-namespace"},
        "spec": {"MySpec": "spec"},
        "status": {
            "conditions": [{"type": "Ready", "status": "True"}],
            "latestCreatedExecution": {"puppy": "kitty"},
        },
    }
    execution_ready = {
        "metadata": {"name": "test-name", "namespace": "test-namespace"},
        "spec": {"MySpec": "spec"},
        "status": {"logUri": "test-log-uri"},
    }
    execution_complete_and_succeeded = {
        "metadata": {"name": "test-name", "namespace": "test-namespace"},
        "spec": {"MySpec": "spec"},
        "status": {
            "logUri": "test-log-uri",
            "completionTime": "Done!",
            "conditions": [{"type": "Completed", "status": "True"}],
        },
    }
    execution_not_found = {
        "metadata": {"name": "test-name", "namespace": "test-namespace"},
        "spec": {"MySpec": "spec"},
        "status": {
            "logUri": "test-log-uri",
            "completionTime": "Done!",
            "conditions": [
                {"type": "Completed", "status": "False", "message": "Not found"}
            ],
        },
    }
    execution_complete_and_failed = {
        "metadata": {"name": "test-name", "namespace": "test-namespace"},
        "spec": {"MySpec": "spec"},
        "status": {
            "logUri": "test-log-uri",
            "completionTime": "Done!",
            "conditions": [
                {"type": "Completed", "status": "False", "message": "test failure"}
            ],
        },
    }

    @pytest.mark.parametrize(
        "keep_job,expected_calls",
        [
            (
                True,
                [
                    "call.jobs().create",
                    "call.jobs().create().execute()",
                ],
            ),
            (
                False,
                [
                    "call.jobs().create",
                    "call.jobs().create().execute()",
                    "call.jobs().get",
                    "call.jobs().get().execute()",
                    "call.jobs().run",
                    "call.jobs().run().execute()",
                ],
            ),
        ],
    )
    async def test_happy_path_api_calls_made_correctly(
        self,
        mock_client,
        cloud_run_worker_job_config,
        keep_job,
        flow_run,
        expected_calls,
    ):
        """Expected behavior:
        Happy path:
        - A call to Job.create and execute
        - A call to Job.get and execute (check status)
        - A call to Job.run and execute (start the job when status is ready)
        - A call to Executions.get and execute (see the status of the Execution)
        - A call to Job.delete and execute if `keep_job` False, otherwise no call
        """
        async with CloudRunWorker("my-work-pool") as cloud_run_worker:
            cloud_run_worker_job_config.keep_job = keep_job
            cloud_run_worker_job_config.prepare_for_flow_run(flow_run, None, None)
            mock_client.jobs().get().execute.return_value = self.job_ready
            mock_client.jobs().run().execute.return_value = self.job_ready
            mock_client.executions().get().execute.return_value = (
                self.execution_complete_and_succeeded
            )
            await cloud_run_worker.run(flow_run, cloud_run_worker_job_config)
            calls = list_mock_calls(mock_client, 3)

            for call, expected_call in zip(calls, expected_calls):
                assert call.startswith(expected_call)

    async def test_happy_path_result(
        self, mock_client, cloud_run_worker_job_config, flow_run
    ):
        """Expected behavior: returns a CloudrunJobResult with status_code 0"""
        async with CloudRunWorker("my-work-pool") as cloud_run_worker:
            cloud_run_worker_job_config.keep_job = True
            cloud_run_worker_job_config.prepare_for_flow_run(flow_run, None, None)
            mock_client.jobs().get().execute.return_value = self.job_ready
            mock_client.jobs().run().execute.return_value = self.job_ready
            mock_client.executions().get().execute.return_value = (
                self.execution_complete_and_succeeded
            )
            res = await cloud_run_worker.run(flow_run, cloud_run_worker_job_config)
            assert isinstance(res, CloudRunWorkerResult)
            assert res.status_code == 0

    @pytest.mark.parametrize(
        "keep_job,expected_calls",
        [
            (
                True,
                [
                    "call.jobs().create",
                    "call.jobs().create().execute()",
                ],
            ),
            (
                False,
                [
                    "call.jobs().create",
                    "call.jobs().create().execute()",
                    "call.jobs().delete",
                    "call.jobs().delete().execute()",
                ],
            ),
        ],
    )
    async def test_behavior_called_when_job_get_fails(
        self,
        monkeypatch,
        mock_client,
        cloud_run_worker_job_config,
        flow_run,
        keep_job,
        expected_calls,
    ):
        """Expected behavior:
        When job create is called, but there is a subsequent exception on a get,
        there should be a delete call for that job if `keep_job` is False
        """
        async with CloudRunWorker("my-work-pool") as cloud_run_worker:
            cloud_run_worker_job_config.keep_job = keep_job

            # Getting job will raise error
            def raise_exception(*args, **kwargs):
                raise Exception("This is an intentional exception")

            monkeypatch.setattr("prefect_gcp.utilities.Job.get", raise_exception)

            with pytest.raises(Exception):
                await cloud_run_worker.run(flow_run, cloud_run_worker_job_config)
            calls = list_mock_calls(mock_client, 0)

            for call, expected_call in zip(calls, expected_calls):
                assert call.startswith(expected_call)

    # Test that RuntimeError raised if something happens with execution
    @pytest.mark.parametrize(
        "keep_job,expected_calls",
        [
            (
                True,
                [
                    "call.jobs().create",
                    "call.jobs().create().execute()",
                    "call.jobs().get",
                    "call.jobs().get().execute()",
                    "call.jobs().run",
                    "call.jobs().run().execute()",
                ],
            ),
            (
                False,
                [
                    "call.jobs().create",
                    "call.jobs().create().execute()",
                    "call.jobs().get",
                    "call.jobs().get().execute()",
                    "call.jobs().run",
                    "call.jobs().run().execute()",
                    "call.jobs().delete",
                    "call.jobs().delete().execute()",
                ],
            ),
        ],
    )
    async def test_behavior_called_when_execution_get_fails(
        self,
        monkeypatch,
        mock_client,
        cloud_run_worker_job_config,
        flow_run,
        keep_job,
        expected_calls,
    ):
        """Expected behavior:
        Job creation is called successfully, the job is found when `get` is called,
        job `run` is called, but the execution fails, there should be a delete
        call for that job if `keep_job` is False, and an exception should be raised.
        """
        async with CloudRunWorker("my-work-pool") as cloud_run_worker:
            cloud_run_worker_job_config.keep_job = keep_job
            mock_client.jobs().get().execute.return_value = self.job_ready
            mock_client.jobs().run().execute.return_value = self.job_ready

            # Getting execution will raise error
            def raise_exception(*args, **kwargs):
                raise Exception("This is an intentional exception")

            monkeypatch.setattr("prefect_gcp.utilities.Execution.get", raise_exception)

            with pytest.raises(Exception):
                await cloud_run_worker.run(flow_run, cloud_run_worker_job_config)
            calls = list_mock_calls(mock_client, 2)
            for call, expected_call in zip(calls, expected_calls):
                assert call.startswith(expected_call)

    async def test_kill_infrastructure_deletes_job(
        self, mock_client, cloud_run_worker_job_config
    ):
        """Test that kill_infrastructure successfully deletes a Cloud Run job."""
        job_name = "test-job-name"

        with mock.patch("prefect_gcp.workers.cloud_run.Job.delete") as mock_delete:
            async with CloudRunWorker("my-work-pool") as worker:
                await worker.kill_infrastructure(
                    infrastructure_pid=job_name,
                    configuration=cloud_run_worker_job_config,
                    grace_seconds=30,
                )

            mock_delete.assert_called_once_with(
                client=mock_client,
                namespace=cloud_run_worker_job_config.project,
                job_name=job_name,
            )

    async def test_kill_infrastructure_raises_not_found(
        self, mock_client, cloud_run_worker_job_config
    ):
        """Test that kill_infrastructure raises InfrastructureNotFound for missing job."""
        job_name = "nonexistent-job"

        # Create a proper mock response with status attribute
        mock_resp = Mock()
        mock_resp.status = 404
        mock_http_error = googleapiclient.errors.HttpError(
            resp=mock_resp, content=b"Not found"
        )

        with mock.patch(
            "prefect_gcp.workers.cloud_run.Job.delete", side_effect=mock_http_error
        ):
            async with CloudRunWorker("my-work-pool") as worker:
                with pytest.raises(InfrastructureNotFound):
                    await worker.kill_infrastructure(
                        infrastructure_pid=job_name,
                        configuration=cloud_run_worker_job_config,
                        grace_seconds=30,
                    )

    def test_watch_job_execution_raises_not_found_on_404(
        self, mock_client, cloud_run_worker_job_config
    ):
        """Test that _watch_job_execution raises InfrastructureNotFound when execution is deleted."""
        # Create a mock execution that is initially running
        mock_execution = Mock()
        mock_execution.is_running.return_value = True
        mock_execution.namespace = "test-namespace"
        mock_execution.name = "test-execution"

        # Create a 404 error for when we try to get the execution
        mock_resp = Mock()
        mock_resp.status = 404
        mock_http_error = googleapiclient.errors.HttpError(
            resp=mock_resp, content=b"Execution not found"
        )

        with mock.patch.object(Execution, "get", side_effect=mock_http_error):
            worker = CloudRunWorker("my-work-pool")
            with pytest.raises(InfrastructureNotFound) as exc_info:
                worker._watch_job_execution(
                    client=mock_client,
                    job_execution=mock_execution,
                    poll_interval=0,
                )

            assert "was deleted" in str(exc_info.value)

    def test_watch_job_execution_and_get_result_handles_deleted_execution(
        self, mock_client, cloud_run_worker_job_config, flow_run
    ):
        """Test that _watch_job_execution_and_get_result handles InfrastructureNotFound gracefully."""
        # Prepare config so it has a proper job_name
        cloud_run_worker_job_config.prepare_for_flow_run(flow_run, None, None)

        # Create a mock execution
        mock_execution = Mock(spec=Execution)
        mock_execution.is_running.return_value = True
        mock_execution.namespace = "test-namespace"
        mock_execution.name = "test-execution"

        # Create a mock logger
        mock_logger = Mock(spec=PrefectLogAdapter)

        worker = CloudRunWorker("my-work-pool")

        # Mock _watch_job_execution on the instance to raise InfrastructureNotFound
        with mock.patch.object(
            worker,
            "_watch_job_execution",
            side_effect=InfrastructureNotFound("Execution was deleted"),
        ):
            result = worker._watch_job_execution_and_get_result(
                configuration=cloud_run_worker_job_config,
                client=mock_client,
                execution=mock_execution,
                logger=mock_logger,
                poll_interval=0,
            )

            # Should return a result with status_code=-1, not raise an exception
            assert isinstance(result, CloudRunWorkerResult)
            assert result.status_code == -1

            # Should log an info message, not an error
            mock_logger.info.assert_called_once()
            assert "was deleted" in mock_logger.info.call_args[0][0]

    def test_watch_job_execution_reraises_non_404_errors(
        self, mock_client, cloud_run_worker_job_config
    ):
        """Test that _watch_job_execution re-raises non-404 HTTP errors."""
        # Create a mock execution that is initially running
        mock_execution = Mock()
        mock_execution.is_running.return_value = True
        mock_execution.namespace = "test-namespace"
        mock_execution.name = "test-execution"

        # Create a 500 error (not 404)
        mock_resp = Mock()
        mock_resp.status = 500
        mock_http_error = googleapiclient.errors.HttpError(
            resp=mock_resp, content=b"Internal server error"
        )

        with mock.patch.object(Execution, "get", side_effect=mock_http_error):
            worker = CloudRunWorker("my-work-pool")
            with pytest.raises(googleapiclient.errors.HttpError) as exc_info:
                worker._watch_job_execution(
                    client=mock_client,
                    job_execution=mock_execution,
                    poll_interval=0,
                )

            assert exc_info.value.status_code == 500

    def test_begin_job_execution_reraises_non_http_errors(
        self, mock_client, cloud_run_worker_job_config
    ):
        """Test that _begin_job_execution propagates non-HttpError exceptions intact."""
        ssl_error = ssl.SSLError(
            "[SSL: UNEXPECTED_EOF_WHILE_READING] unexpected eof while reading"
        )
        cloud_run_worker_job_config.job_body["metadata"]["name"] = "my-job-name"
        mock_logger = Mock(spec=PrefectLogAdapter)
        worker = CloudRunWorker("my-work-pool")

        with mock.patch("prefect_gcp.workers.cloud_run.Job.run", side_effect=ssl_error):
            with pytest.raises(ssl.SSLError) as exc_info:
                worker._begin_job_execution(
                    configuration=cloud_run_worker_job_config,
                    client=mock_client,
                    logger=mock_logger,
                )

        assert exc_info.value is ssl_error
