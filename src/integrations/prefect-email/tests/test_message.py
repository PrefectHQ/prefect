import asyncio
import base64
import email
import email.policy
import pathlib
import socket
from unittest.mock import MagicMock

import pytest
from prefect_email import EmailServerCredentials
from prefect_email.message import email_send_message

from prefect import flow

EMAIL_TO = [
    "someone@email.com",
    "someone@email.com, someone_else@email.com",
    ["some_1@email.com", "some_2@email.com"],
    None,
]
EMAIL_TO_CC = [
    "cc_someone@email.com",
    "cc_someone@email.com, cc_someone_else@email.com",
    ["cc_some_1@email.com", "cc_some_2@email.com"],
    None,
]
EMAIL_TO_BCC = [
    "bcc_someone@email.com",
    "bcc_someone@email.com, bcc_someone_else@email.com",
    ["bcc_some_1@email.com", "bcc_some_2@email.com"],
    None,
]


@pytest.mark.parametrize("email_to", EMAIL_TO)
@pytest.mark.parametrize("email_to_cc", EMAIL_TO_CC)
@pytest.mark.parametrize("email_to_bcc", EMAIL_TO_BCC)
async def test_email_send_message(
    email_to, email_to_cc, email_to_bcc, email_server_credentials
):
    subject = "Example Flow Notification"
    msg_plain = "This proves msg plain is attached first!"
    msg = '<h1>This proves msg is attached second!</h1><img src="cid:image1">'

    attachment = pathlib.Path(__file__).parent.absolute() / "attachment.txt"
    with open(attachment, "rb") as f:
        attachment_text = f.read()

    inline_image_path = pathlib.Path(__file__).parent.absolute() / "image.png"
    inline_image_data = inline_image_path.read_bytes()

    @flow
    async def test_flow():
        message = await email_send_message(
            email_server_credentials=email_server_credentials,
            subject=subject,
            msg=msg,
            msg_plain=msg_plain,
            attachments=[attachment],
            inline_images={"image1": str(inline_image_path)},
            email_to=email_to,
            email_to_cc=email_to_cc,
            email_to_bcc=email_to_bcc,
        )
        return message

    email_to_dict = {"To": email_to, "Cc": email_to_cc, "Bcc": email_to_bcc}

    if all(val is None for val in email_to_dict.values()):
        with pytest.raises(ValueError):
            await test_flow()
        return

    message = await test_flow()
    assert message["Subject"] == subject
    assert message["From"] == email_server_credentials.username
    plain_part, html_part = message.get_payload()[0].get_payload()
    assert plain_part.get_payload() == msg_plain
    assert html_part.get_payload() == msg
    attachment = message.get_payload()[1].get_payload()
    assert base64.b64decode(attachment) == attachment_text

    inline_image_part = message.get_payload()[2]
    assert inline_image_part["Content-ID"] == "<image1>"
    assert inline_image_part["Content-Disposition"] == "inline"
    image = inline_image_part.get_payload()
    assert base64.b64decode(image) == inline_image_data

    for key, val in email_to_dict.items():
        if isinstance(val, list):
            val = ", ".join(val)
        assert message[key] == val


async def test_attachment_uses_same_path_for_contents_and_name(
    tmp_path, email_server_credentials
):
    attachment = tmp_path / "report.txt"
    attachment.write_bytes(b"report")
    path = MagicMock(spec=pathlib.Path)
    path.__fspath__.return_value = str(attachment)

    message = await email_send_message.fn(
        email_server_credentials=email_server_credentials,
        subject="Report",
        msg="Report attached",
        attachments=[path],
        email_to="someone@email.com",
    )

    part = message.get_payload()[-1]
    assert part.get_filename() == attachment.name
    assert part.get_payload(decode=True) == b"report"
    path.__fspath__.assert_called_once_with()


@pytest.mark.parametrize("filename", ["Q3 report.txt", "résumé.txt"])
async def test_email_send_message_attachment_filename(
    filename, tmp_path, email_server_credentials
):
    attachment = tmp_path / filename
    attachment.write_bytes(b"attachment contents")

    @flow
    async def test_flow():
        return await email_send_message(
            email_server_credentials=email_server_credentials,
            subject="Example Flow Notification",
            msg="<h1>Report attached</h1>",
            attachments=[str(attachment)],
            email_to="someone@email.com",
        )

    message = await test_flow()

    # parse the message as a mail client would receive it
    received = email.message_from_bytes(message.as_bytes(), policy=email.policy.default)
    assert [part.get_filename() for part in received.iter_attachments()] == [filename]


async def test_email_send_message_plain_and_html_are_alternatives(
    email_server_credentials,
):
    @flow
    async def test_flow():
        return await email_send_message(
            email_server_credentials=email_server_credentials,
            subject="Example Flow Notification",
            msg="<h1>Hello</h1>",
            msg_plain="Hello",
            email_to="someone@email.com",
        )

    message = await test_flow()

    # parse the message as a mail client would receive it; the two bodies must
    # be alternatives, otherwise clients show both of them
    received = email.message_from_bytes(message.as_bytes(), policy=email.policy.default)
    alternatives = [
        part
        for part in received.walk()
        if part.get_content_type() == "multipart/alternative"
    ]
    assert len(alternatives) == 1
    assert [
        (part.get_content_type(), part.get_content().strip())
        for part in alternatives[0].iter_parts()
    ] == [("text/plain", "Hello"), ("text/html", "<h1>Hello</h1>")]


@pytest.mark.parametrize(
    "recipient_arg, header",
    [("email_to", "To"), ("email_to_cc", "Cc"), ("email_to_bcc", "Bcc")],
)
async def test_email_send_message_omits_recipient_headers_that_are_not_given(
    recipient_arg, header, email_server_credentials
):
    @flow
    async def test_flow():
        return await email_send_message(
            email_server_credentials=email_server_credentials,
            subject="Example Flow Notification",
            msg="<h1>Hello</h1>",
            **{recipient_arg: "someone_else@email.com"},
        )

    message = await test_flow()

    # parse the message as a mail client would receive it; an empty To or Cc
    # header is not valid (RFC 5322 requires at least one address)
    received = email.message_from_bytes(message.as_bytes(), policy=email.policy.default)
    assert [key for key in received.keys() if key in ("To", "Cc", "Bcc")] == [header]
    assert received[header] == "someone_else@email.com"


@pytest.mark.parametrize("smtp_type", ["SSL", "STARTTLS", "INSECURE"])
async def test_email_send_message_server_never_answers(smtp_type, monkeypatch):
    monkeypatch.setattr("prefect_email.credentials.SMTP_TIMEOUT", 0.5)

    # The kernel accepts the connection, but nothing ever answers on it.
    with socket.create_server(("127.0.0.1", 0)) as server:
        sending = asyncio.create_task(
            email_send_message.fn(
                email_server_credentials=EmailServerCredentials(
                    smtp_server="127.0.0.1",
                    smtp_type=smtp_type,
                    smtp_port=server.getsockname()[1],
                ),
                subject="subject",
                msg="message",
                email_to="someone@email.com",
            )
        )
        await asyncio.sleep(0.1)
        assert not sending.done(), "the event loop should not wait for the server"
        with pytest.raises(OSError, match="timed out"):
            await sending
