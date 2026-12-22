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
