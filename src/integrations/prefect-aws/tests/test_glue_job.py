from unittest.mock import MagicMock

import pytest
from moto import mock_aws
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
        with pytest.raises(RuntimeError, match="^err$"):
            glue_job_run.wait_for_completion()
        assert glue_job_client.get_job_run.call_count == 1


@pytest.mark.parametrize("state", ["FAILED", "STOPPED", "ERROR", "TIMEOUT", "EXPIRED"])
@pytest.mark.parametrize("error_message", [None, ""])
def test_wait_for_completion_error_states_without_error_message(
    glue_job_client, state, error_message
):
    job_run = {"JobName": "test_job_name", "JobRunState": state}
    if error_message is not None:
        job_run["ErrorMessage"] = error_message

    glue_job_client.get_job_run = MagicMock(return_value={"JobRun": job_run})
    glue_job_run = GlueJobRun(
        job_name="test_job_name",
        job_id="jr_test",
        job_watch_poll_interval=0,
        client=glue_job_client,
    )

    with pytest.raises(RuntimeError, match=f"^{state}$"):
        glue_job_run.wait_for_completion()
    assert glue_job_client.get_job_run.call_count == 1


def test_wait_for_completion_stops_polling_on_expired(glue_job_client):
    glue_job_client.get_job_run = MagicMock(
        side_effect=[
            {"JobRun": {"JobName": "test_job_name", "JobRunState": "RUNNING"}},
            {"JobRun": {"JobName": "test_job_name", "JobRunState": "EXPIRED"}},
        ]
    )
    glue_job_run = GlueJobRun(
        job_name="test_job_name",
        job_id="jr_test",
        job_watch_poll_interval=0,
        client=glue_job_client,
    )

    with pytest.raises(RuntimeError, match="^EXPIRED$"):
        glue_job_run.wait_for_completion()
    assert glue_job_client.get_job_run.call_count == 2


@pytest.mark.parametrize("state", ["FAILED", "STOPPED", "EXPIRED"])
def test_wait_for_completion_preserves_error_message(glue_job_client, state):
    glue_job_client.get_job_run = MagicMock(
        return_value={
            "JobRun": {
                "JobName": "test_job_name",
                "JobRunState": state,
                "ErrorMessage": "Example Glue failure",
            }
        }
    )
    glue_job_run = GlueJobRun(
        job_name="test_job_name",
        job_id="jr_test",
        job_watch_poll_interval=0,
        client=glue_job_client,
    )

    with pytest.raises(RuntimeError, match="^Example Glue failure$"):
        glue_job_run.wait_for_completion()
    assert glue_job_client.get_job_run.call_count == 1


def test_wait_for_completion_polls_non_terminal_states(glue_job_client):
    glue_job_client.get_job_run = MagicMock(
        side_effect=[
            {"JobRun": {"JobName": "test_job_name", "JobRunState": state}}
            for state in ["STARTING", "WAITING", "RUNNING", "STOPPING", "SUCCEEDED"]
        ]
    )
    glue_job_run = GlueJobRun(
        job_name="test_job_name",
        job_id="jr_test",
        job_watch_poll_interval=0,
        client=glue_job_client,
    )

    glue_job_run.wait_for_completion()
    assert glue_job_client.get_job_run.call_count == 5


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


async def test_trigger(aws_credentials, glue_job_client):
    glue_job_client.create_job(
        Name="test_job_name", Role="test-role", Command={}, DefaultArguments={}
    )
    glue_job = GlueJobBlock(
        job_name="test_job_name",
        arguments={"arg1": "value1"},
        aws_credential=aws_credentials,
    )
    glue_job._get_client = MagicMock(side_effect=[glue_job_client])
    glue_job._start_job = MagicMock(side_effect=["test_job_id"])
    glue_job_run = await glue_job.trigger()
    assert isinstance(glue_job_run, GlueJobRun)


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
