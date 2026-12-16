"""Notification blocks for Amazon Simple Notification Service (SNS)."""

from botocore.exceptions import BotoCoreError, ClientError
from pydantic import Field

from prefect._internal.compatibility.async_dispatch import async_dispatch
from prefect.blocks.abstract import NotificationError
from prefect.blocks.notifications import NotificationBlock
from prefect.utilities.asyncutils import run_sync_in_worker_thread
from prefect_aws.credentials import AwsCredentials


class SNS(NotificationBlock):
    """Publish notification messages to an Amazon SNS topic.

    Args:
        topic_arn: ARN of the SNS topic to publish notifications to.
        aws_credentials: AWS credentials to use when publishing notifications.

    Examples:
        Send a notification:

        ```python
        from prefect_aws import AwsCredentials
        from prefect_aws.sns import SNS

        sns = SNS(
            topic_arn="arn:aws:sns:us-east-1:123456789012:prefect-notifications",
            aws_credentials=AwsCredentials(region_name="us-east-1"),
        )
        sns.notify("The flow completed.", subject="Flow complete")
        ```
    """

    _block_type_name = "SNS Notification"

    topic_arn: str = Field(
        default=...,
        description="ARN of the SNS topic to publish notifications to.",
    )
    aws_credentials: AwsCredentials = Field(
        default=...,
        description="AWS credentials to use when publishing notifications.",
    )

    def _publish(self, body: str, subject: str | None = None) -> None:
        publish_kwargs = {"TopicArn": self.topic_arn, "Message": body}
        if subject is not None:
            publish_kwargs["Subject"] = subject

        client = self.aws_credentials.get_client("sns")
        client.publish(**publish_kwargs)

    def _handle_failure(self, error: Exception) -> None:
        message = f"Failed to send SNS notification: {error}"
        self.logger.error(message)
        if self._raise_on_failure:
            raise NotificationError(log=message) from error

    async def _notify_async(self, body: str, subject: str | None = None) -> None:
        try:
            await run_sync_in_worker_thread(self._publish, body, subject)
        except (BotoCoreError, ClientError) as exc:
            self._handle_failure(exc)

    @async_dispatch(_notify_async)
    def notify(self, body: str, subject: str | None = None) -> None:
        """Publish a message to the configured SNS topic.

        Args:
            body: The message body to publish.
            subject: Optional subject for the SNS message.
        """
        try:
            self._publish(body, subject)
        except (BotoCoreError, ClientError) as exc:
            self._handle_failure(exc)
