import inspect
from unittest.mock import MagicMock

import pytest
from moto import mock_aws
from prefect_aws import AwsCredentials
from prefect_aws.glue_job import GlueJobBlock, GlueJobRun


@pytest.fixture(scope="function")
def glue_job_client(aws_credentials):
    with mock_aws():
        boto_session = aws_credentials.get_boto3_session()
        yield boto_session.client("glue", region_name="us-east-1")


async def test_fetch_result(aws_credentials, glue_job_client):
    glue_job_client.create_job(
        Name="test_job_name", Role="test-role", Command={}, DefaultArguments={}
    )
    job_run_id = glue_job_client.start_job_run(
        JobName="test_job_name",
        Arguments={},
    )["JobRunId"]
    glue_job_run = GlueJobRun(
        job_name="test_job_name", job_id=job_run_id, client=glue_job_client
    )
    result = await glue_job_run.fetch_result()
    assert result == "SUCCEEDED"


def test_wait_for_completion(aws_credentials, glue_job_client):
    with mock_aws():
        glue_job_client.create_job(
            Name="test_job_name", Role="test-role", Command={}, DefaultArguments={}
        )
        job_run_id = glue_job_client.start_job_run(
            JobName="test_job_name",
            Arguments={},
        )["JobRunId"]

        glue_job_run = GlueJobRun(
            job_name="test_job_name",
            job_id=job_run_id,
            job_watch_poll_interval=0.1,
            client=glue_job_client,
        )

        glue_job_client.get_job_run = MagicMock(
            side_effect=[
                {
                    "JobRun": {
                        "JobName": "test_job_name",
                        "JobRunState": "RUNNING",
                    }
                },
                {
                    "JobRun": {
                        "JobName": "test_job_name",
                        "JobRunState": "SUCCEEDED",
                    }
                },
            ]
        )
        glue_job_run.wait_for_completion()


def test_wait_for_completion_fail(aws_credentials, glue_job_client):
    with mock_aws():
        glue_job_client.create_job(
            Name="test_job_name", Role="test-role", Command={}, DefaultArguments={}
        )
        job_run_id = glue_job_client.start_job_run(
            JobName="test_job_name",
            Arguments={},
        )["JobRunId"]

        glue_job_client.get_job_run = MagicMock(
            side_effect=[
                {
                    "JobRun": {
                        "JobName": "test_job_name",
                        "JobRunState": "FAILED",
                        "ErrorMessage": "err",
                    }
                },
            ]
        )
        glue_job_run = GlueJobRun(
            job_name="test_job_name", job_id=job_run_id, client=glue_job_client
        )
        with pytest.raises(RuntimeError):
            glue_job_run.wait_for_completion()


def test__get_job_run(aws_credentials, glue_job_client):
    with mock_aws():
        glue_job_client.create_job(
            Name="test_job_name", Role="test-role", Command={}, DefaultArguments={}
        )
        job_run_id = glue_job_client.start_job_run(
            JobName="test_job_name",
            Arguments={},
        )["JobRunId"]

        glue_job_run = GlueJobRun(
            job_name="test_job_name", job_id=job_run_id, client=glue_job_client
        )
        response = glue_job_run._get_job_run()
        assert response["JobRun"]["JobRunState"] == "SUCCEEDED"


async def test_trigger_async(aws_credentials, glue_job_client):
    glue_job_client.create_job(
        Name="test_job_name", Role="test-role", Command={}, DefaultArguments={}
    )
    glue_job = GlueJobBlock(
        job_name="test_job_name",
        arguments={"arg1": "value1"},
        aws_credentials=aws_credentials,
    )
    glue_job._get_client = MagicMock(return_value=glue_job_client)
    glue_job._start_job = MagicMock(return_value="test_job_id")
    glue_job_run = await glue_job.trigger()
    assert isinstance(glue_job_run, GlueJobRun)
    assert glue_job_run.job_id == "test_job_id"
    assert glue_job_run._aws_credentials is aws_credentials
    assert glue_job_run._client is None
    assert "client" not in GlueJobRun.model_fields
    assert "aws_credentials" not in glue_job_run.model_dump()


def test_trigger_sync_returns_glue_job_run(aws_credentials, glue_job_client):
    """Sync callers must get a GlueJobRun, not a coroutine (issue #19523)."""
    glue_job_client.create_job(
        Name="test_job_name", Role="test-role", Command={}, DefaultArguments={}
    )
    glue_job = GlueJobBlock(
        job_name="test_job_name",
        arguments={"arg1": "value1"},
        aws_credentials=aws_credentials,
    )
    glue_job._get_client = MagicMock(return_value=glue_job_client)
    glue_job._start_job = MagicMock(return_value="test_job_id")

    glue_job_run = glue_job.trigger()

    assert not inspect.iscoroutine(glue_job_run)
    assert isinstance(glue_job_run, GlueJobRun)
    assert glue_job_run.job_id == "test_job_id"
    assert glue_job_run._aws_credentials is aws_credentials
    assert hasattr(glue_job_run, "wait_for_completion")


def test_start_job(aws_credentials, glue_job_client):
    with mock_aws():
        glue_job_client.create_job(
            Name="test_job_name", Role="test-role", Command={}, DefaultArguments={}
        )
        glue_job = GlueJobBlock(job_name="test_job_name", arguments={"arg1": "value1"})

        glue_job_client.start_job_run = MagicMock(
            side_effect=[{"JobRunId": "test_job_run_id"}]
        )
        job_run_id = glue_job._start_job(glue_job_client)
        assert job_run_id == "test_job_run_id"
        glue_job_client.start_job_run.assert_called_once_with(
            JobName="test_job_name", Arguments={"arg1": "value1"}
        )


def test_start_job_omits_arguments_when_unset(aws_credentials, glue_job_client):
    """boto3 rejects Arguments=None; omit the kwarg when unset (#19523 / review)."""
    with mock_aws():
        glue_job_client.create_job(
            Name="test_job_name", Role="test-role", Command={}, DefaultArguments={}
        )
        glue_job = GlueJobBlock(job_name="test_job_name", arguments=None)
        glue_job_client.start_job_run = MagicMock(
            side_effect=[{"JobRunId": "test_job_run_id"}]
        )

        job_run_id = glue_job._start_job(glue_job_client)

        assert job_run_id == "test_job_run_id"
        glue_job_client.start_job_run.assert_called_once_with(JobName="test_job_name")


def test_start_job_fail_because_not_exist_job(aws_credentials, glue_job_client):
    with mock_aws():
        glue_job = GlueJobBlock(job_name="test_job_name", arguments={"arg1": "value1"})
        with pytest.raises(RuntimeError):
            glue_job._start_job(glue_job_client)


def test_get_client(aws_credentials):
    with mock_aws():
        glue_job_run = GlueJobBlock(
            job_name="test_job_name", aws_credentials=aws_credentials
        )
        client = glue_job_run._get_client()
        assert hasattr(client, "get_job_run")


def test_trigger_wait_without_arguments(aws_credentials):
    """Moto: trigger().wait_for_completion() with no Arguments (#19523 review)."""
    with mock_aws():
        session = aws_credentials.get_boto3_session()
        client = session.client("glue", region_name="us-east-1")
        client.create_job(
            Name="test_job_name", Role="test-role", Command={}, DefaultArguments={}
        )

        glue_job = GlueJobBlock(
            job_name="test_job_name",
            aws_credentials=aws_credentials,
        )
        glue_job_run = glue_job.trigger()

        assert not inspect.iscoroutine(glue_job_run)
        assert isinstance(glue_job_run, GlueJobRun)
        assert "aws_credentials" not in glue_job_run.model_dump()
        assert "client" not in GlueJobRun.model_fields

        glue_job_run.job_watch_poll_interval = 0.01
        glue_job_run._get_client = MagicMock(
            return_value=MagicMock(
                get_job_run=MagicMock(
                    return_value={
                        "JobRun": {
                            "JobName": "test_job_name",
                            "JobRunState": "SUCCEEDED",
                        }
                    }
                )
            )
        )
        glue_job_run.wait_for_completion()


def test_restored_run_can_poll(aws_credentials):
    """Public fields round-trip; reattached credentials recreate the client."""
    with mock_aws():
        session = aws_credentials.get_boto3_session()
        client = session.client("glue", region_name="us-east-1")
        client.create_job(
            Name="test_job_name", Role="test-role", Command={}, DefaultArguments={}
        )
        job_run_id = client.start_job_run(JobName="test_job_name")["JobRunId"]

        original = GlueJobRun(
            job_name="test_job_name",
            job_id=job_run_id,
            job_watch_poll_interval=0.01,
            aws_credentials=aws_credentials,
        )

        dumped = original.model_dump()
        assert "aws_credentials" not in dumped
        assert "client" not in dumped
        assert "aws_session_token" not in str(dumped)

        restored = GlueJobRun.model_validate(dumped)
        restored._aws_credentials = aws_credentials
        restored._get_client = MagicMock(
            return_value=MagicMock(
                get_job_run=MagicMock(
                    return_value={
                        "JobRun": {
                            "JobName": "test_job_name",
                            "JobRunState": "SUCCEEDED",
                        }
                    }
                )
            )
        )
        restored.wait_for_completion()


def test_explicit_client_constructor_path(aws_credentials, glue_job_client):
    """Callers monitoring an already-started job may pass client= (kept private)."""
    glue_job_client.create_job(
        Name="test_job_name", Role="test-role", Command={}, DefaultArguments={}
    )
    job_run_id = glue_job_client.start_job_run(JobName="test_job_name")["JobRunId"]

    glue_job_run = GlueJobRun(
        job_name="test_job_name",
        job_id=job_run_id,
        client=glue_job_client,
    )

    assert glue_job_run._client is glue_job_client
    assert "client" not in GlueJobRun.model_fields
    assert "client" not in glue_job_run.model_dump()
    assert glue_job_run._get_client() is glue_job_client
    assert glue_job_run._get_job_run()["JobRun"]["JobRunState"] == "SUCCEEDED"


def test_aws_credentials_dict_constructor_path(aws_credentials):
    """Dict aws_credentials inputs must still coerce like the old public Field."""
    with mock_aws():
        session = aws_credentials.get_boto3_session()
        client = session.client("glue", region_name="us-east-1")
        client.create_job(
            Name="test_job_name", Role="test-role", Command={}, DefaultArguments={}
        )
        job_run_id = client.start_job_run(JobName="test_job_name")["JobRunId"]

        creds_dict = {
            "aws_access_key_id": "access_key_id",
            "aws_secret_access_key": "secret_access_key",
            "region_name": "us-east-1",
        }
        glue_job_run = GlueJobRun(
            job_name="test_job_name",
            job_id=job_run_id,
            aws_credentials=creds_dict,
        )

        assert isinstance(glue_job_run._aws_credentials, AwsCredentials)
        assert glue_job_run._aws_credentials.region_name == "us-east-1"
        assert "aws_credentials" not in glue_job_run.model_dump()
        assert "secret_access_key" not in repr(glue_job_run)
        assert glue_job_run._get_job_run()["JobRun"]["JobRunState"] == "SUCCEEDED"


def test_model_validate_coerces_aws_credentials_dict(aws_credentials):
    """model_validate({..., aws_credentials: {...}}) must normalize credentials."""
    with mock_aws():
        session = aws_credentials.get_boto3_session()
        client = session.client("glue", region_name="us-east-1")
        client.create_job(
            Name="test_job_name", Role="test-role", Command={}, DefaultArguments={}
        )
        job_run_id = client.start_job_run(JobName="test_job_name")["JobRunId"]

        glue_job_run = GlueJobRun.model_validate(
            {
                "job_name": "test_job_name",
                "job_id": job_run_id,
                "aws_credentials": {
                    "aws_access_key_id": "access_key_id",
                    "aws_secret_access_key": "secret_access_key",
                    "region_name": "us-east-1",
                },
            }
        )
        assert isinstance(glue_job_run._aws_credentials, AwsCredentials)
        assert glue_job_run._get_job_run()["JobRun"]["JobRunState"] == "SUCCEEDED"


def test_explicit_client_preferred_over_credentials(aws_credentials, glue_job_client):
    """When both are passed, the explicit client wins for polling."""
    glue_job_client.create_job(
        Name="test_job_name", Role="test-role", Command={}, DefaultArguments={}
    )
    job_run_id = glue_job_client.start_job_run(JobName="test_job_name")["JobRunId"]

    glue_job_run = GlueJobRun(
        job_name="test_job_name",
        job_id=job_run_id,
        client=glue_job_client,
        aws_credentials=aws_credentials,
    )
    assert glue_job_run._get_client() is glue_job_client
    assert glue_job_run._get_job_run()["JobRun"]["JobRunState"] == "SUCCEEDED"
