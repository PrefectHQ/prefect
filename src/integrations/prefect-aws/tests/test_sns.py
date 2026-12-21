import boto3
import pytest
from botocore.client import BaseClient
from botocore.stub import Stubber
from prefect_aws import SNS, AwsCredentials

from prefect.blocks.abstract import NotificationError

TOPIC_ARN = "arn:aws:sns:us-east-1:123456789012:prefect-notifications"


@pytest.fixture
def sns_client(
    monkeypatch: pytest.MonkeyPatch,
) -> tuple[AwsCredentials, BaseClient]:
    aws_credentials = AwsCredentials(
        aws_access_key_id="access_key_id",
        aws_secret_access_key="secret_access_key",
        region_name="us-east-1",
    )
    client = boto3.client(
        "sns",
        aws_access_key_id="access_key_id",
        aws_secret_access_key="secret_access_key",
        region_name="us-east-1",
    )
    monkeypatch.setattr(AwsCredentials, "get_client", lambda _self, _type: client)
    return aws_credentials, client


def test_notify_publishes_message_and_subject(sns_client):
    aws_credentials, client = sns_client
    block = SNS(topic_arn=TOPIC_ARN, aws_credentials=aws_credentials)
    stubber = Stubber(client)
    stubber.add_response(
        "publish",
        {"MessageId": "message-id"},
        {
            "TopicArn": TOPIC_ARN,
            "Message": "The flow completed.",
            "Subject": "Flow complete",
        },
    )

    with stubber, block.raise_on_failure():
        block.notify("The flow completed.", subject="Flow complete")

    stubber.assert_no_pending_responses()


async def test_notify_async_publishes_message_without_subject(sns_client):
    aws_credentials, client = sns_client
    block = SNS(topic_arn=TOPIC_ARN, aws_credentials=aws_credentials)
    stubber = Stubber(client)
    stubber.add_response(
        "publish",
        {"MessageId": "message-id"},
        {"TopicArn": TOPIC_ARN, "Message": "The flow completed."},
    )

    with stubber, block.raise_on_failure():
        await block.notify("The flow completed.")

    stubber.assert_no_pending_responses()


def test_notify_logs_failure_without_raising_by_default(sns_client, caplog):
    aws_credentials, client = sns_client
    block = SNS(topic_arn=TOPIC_ARN, aws_credentials=aws_credentials)
    stubber = Stubber(client)
    stubber.add_client_error(
        "publish",
        service_error_code="AuthorizationError",
        service_message="not authorized",
        http_status_code=403,
        expected_params={"TopicArn": TOPIC_ARN, "Message": "The flow completed."},
    )

    with stubber:
        block.notify("The flow completed.")

    stubber.assert_no_pending_responses()
    assert "Failed to send SNS notification" in caplog.text


def test_notify_raises_notification_error_when_requested(sns_client):
    aws_credentials, client = sns_client
    block = SNS(topic_arn=TOPIC_ARN, aws_credentials=aws_credentials)
    stubber = Stubber(client)
    stubber.add_client_error(
        "publish",
        service_error_code="AuthorizationError",
        service_message="not authorized",
        http_status_code=403,
        expected_params={"TopicArn": TOPIC_ARN, "Message": "The flow completed."},
    )

    with (
        stubber,
        block.raise_on_failure(),
        pytest.raises(NotificationError) as exc_info,
    ):
        block.notify("The flow completed.")

    stubber.assert_no_pending_responses()
    assert "Failed to send SNS notification" in exc_info.value.log
