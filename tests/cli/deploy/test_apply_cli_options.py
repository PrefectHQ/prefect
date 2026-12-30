import pytest
from rich.console import Console

from prefect.cli.deploy._config import _apply_cli_options_to_deploy_config


def test_cli_job_variables_merge_with_yaml_job_variables():
    deploy_config, _ = _apply_cli_options_to_deploy_config(
        {"work_pool": {"name": "test-pool", "job_variables": {"env": "prod"}}},
        {"variables": ["replicas=2"]},
        console=Console(),
    )

    assert deploy_config["work_pool"]["job_variables"] == {
        "env": "prod",
        "replicas": 2,
    }


@pytest.mark.parametrize(
    "variable",
    [
        '{"env": {"EXTRA_PIP_PACKAGES": "s3fs==2024.6.1"}}',
        ' {"env": {"EXTRA_PIP_PACKAGES": "s3fs==2024.6.1"}}',
    ],
)
def test_cli_json_job_variables_may_contain_equals_signs(variable: str):
    deploy_config, variable_overrides = _apply_cli_options_to_deploy_config(
        {},
        {"variables": [variable]},
        console=Console(),
    )

    expected = {"env": {"EXTRA_PIP_PACKAGES": "s3fs==2024.6.1"}}
    assert deploy_config["work_pool"]["job_variables"] == expected
    assert variable_overrides == expected
