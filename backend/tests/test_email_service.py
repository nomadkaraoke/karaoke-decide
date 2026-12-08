"""Tests for EmailService's Postmark send path and SMTP fallback."""

import logging
import smtplib
from collections.abc import Iterator
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest

from backend.config import BackendSettings
from backend.services.email_service import EmailService


@pytest.fixture
def service() -> EmailService:
    return EmailService(
        BackendSettings(
            environment="development",
            google_cloud_project="test-project",
            postmark_server_token="tok",
            postmark_from_email="Nomad Karaoke <decide@example.com>",
        )
    )


def _response(status_code: int, json_body: dict[str, Any] | None = None) -> httpx.Response:
    request = httpx.Request("POST", "https://api.postmarkapp.com/email")
    if json_body is not None:
        return httpx.Response(status_code, json=json_body, request=request)
    return httpx.Response(status_code, text="<html><center><h1>403 Forbidden</h1></center></html>", request=request)


@pytest.fixture
def mock_post() -> Iterator[AsyncMock]:
    with patch("backend.services.email_service.httpx.AsyncClient") as client_cls:
        post = AsyncMock()
        client_cls.return_value.__aenter__.return_value.post = post
        yield post


@pytest.fixture
def mock_smtp() -> Iterator[tuple[MagicMock, MagicMock]]:
    with patch("backend.services.email_service.smtplib.SMTP") as smtp_cls:
        smtp = smtp_cls.return_value
        yield smtp_cls, smtp


async def test_api_success_does_not_use_smtp(
    service: EmailService, mock_post: AsyncMock, mock_smtp: tuple[MagicMock, MagicMock]
) -> None:
    mock_post.return_value = _response(200, {"MessageID": "abc"})

    assert await service._send("user@nomadkaraoke.com", "Subj", "<p>x</p>") is True
    mock_smtp[0].assert_not_called()


async def test_html_403_falls_back_to_smtp(
    service: EmailService, mock_post: AsyncMock, mock_smtp: tuple[MagicMock, MagicMock]
) -> None:
    """The prod failure mode: nginx HTML 403 from Postmark's edge."""
    smtp_cls, smtp = mock_smtp
    mock_post.return_value = _response(403)

    assert await service._send("user@nomadkaraoke.com", "Ünïcode", "<p>x</p>") is True
    smtp_cls.assert_called_once_with("smtp.postmarkapp.com", 587, timeout=15)
    smtp.starttls.assert_called_once()
    smtp.login.assert_called_once_with("tok", "tok")
    msg = smtp.send_message.call_args.args[0]
    assert msg["To"] == "user@nomadkaraoke.com"
    assert msg["From"] == "Nomad Karaoke <decide@example.com>"
    assert msg["Subject"] == "Ünïcode"
    assert msg["X-PM-Message-Stream"] == "outbound"
    assert msg.get_body(("html",)).get_content().strip() == "<p>x</p>"


@pytest.mark.parametrize(
    "status,body",
    [
        (403, {"ErrorCode": 10, "Message": "Bad or missing API token"}),
        (422, {"ErrorCode": 406, "Message": "Inactive recipient"}),
    ],
)
async def test_json_postmark_errors_do_not_fall_back(
    service: EmailService,
    mock_post: AsyncMock,
    mock_smtp: tuple[MagicMock, MagicMock],
    status: int,
    body: dict[str, Any],
) -> None:
    mock_post.return_value = _response(status, body)

    assert await service._send("user@nomadkaraoke.com", "Subj", "<p>x</p>") is False
    mock_smtp[0].assert_not_called()


async def test_connect_error_falls_back_to_smtp(
    service: EmailService, mock_post: AsyncMock, mock_smtp: tuple[MagicMock, MagicMock]
) -> None:
    mock_post.side_effect = httpx.ConnectError("unreachable")

    assert await service._send("user@nomadkaraoke.com", "Subj", "<p>x</p>") is True
    mock_smtp[1].send_message.assert_called_once()


async def test_read_timeout_does_not_fall_back(
    service: EmailService, mock_post: AsyncMock, mock_smtp: tuple[MagicMock, MagicMock]
) -> None:
    """Postmark may already have accepted it; resending could duplicate."""
    mock_post.side_effect = httpx.ReadTimeout("no response")

    assert await service._send("user@nomadkaraoke.com", "Subj", "<p>x</p>") is False
    mock_smtp[0].assert_not_called()


async def test_smtp_failure_returns_false(
    service: EmailService, mock_post: AsyncMock, mock_smtp: tuple[MagicMock, MagicMock]
) -> None:
    mock_post.return_value = _response(403)
    mock_smtp[1].login.side_effect = smtplib.SMTPAuthenticationError(535, b"bad")

    assert await service._send("user@nomadkaraoke.com", "Subj", "<p>x</p>") is False


async def test_smtp_header_injection_returns_false(
    service: EmailService, mock_post: AsyncMock, mock_smtp: tuple[MagicMock, MagicMock]
) -> None:
    mock_post.return_value = _response(403)

    assert await service._send("user@nomadkaraoke.com", "Subj\nBcc: evil@example.com", "<p>x</p>") is False
    mock_smtp[1].send_message.assert_not_called()


async def test_quit_failure_after_send_still_reports_success(
    service: EmailService, mock_post: AsyncMock, mock_smtp: tuple[MagicMock, MagicMock]
) -> None:
    """Postmark already accepted the message; a failed QUIT must not trigger a resend."""
    mock_post.return_value = _response(403)
    mock_smtp[1].quit.side_effect = smtplib.SMTPServerDisconnected("gone")

    assert await service._send("user@nomadkaraoke.com", "Subj", "<p>x</p>") is True
    mock_smtp[1].close.assert_called_once()


@pytest.mark.parametrize(
    "recipient",
    [
        "e2e-test-do-not-use@example.com",
        "someone@EXAMPLE.ORG",
        "a@example.net",
        "a@mail.example.com",
        "a@foo.example",
        "a@foo.test",
        "a@foo.invalid",
        "a@foo.localhost",
        "a@localhost",
        "a@example.com.",
    ],
)
async def test_reserved_domains_are_skipped_without_sending(
    service: EmailService,
    mock_post: AsyncMock,
    mock_smtp: tuple[MagicMock, MagicMock],
    recipient: str,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """RFC 2606/6761 domains can't receive mail; sending hard-bounces and suppresses them."""
    with caplog.at_level(logging.INFO, logger="backend.services.email_service"):
        assert await service._send(recipient, "Subj", "<p>x</p>") is True
    mock_post.assert_not_called()
    mock_smtp[0].assert_not_called()
    assert any("skipping send to reserved domain" in r.getMessage() for r in caplog.records)


@pytest.mark.parametrize(
    "recipient",
    ["user@nomadkaraoke.com", "user@examples.com", "user@myexample.com", "user@example.co.uk"],
)
async def test_normal_domains_still_post(service: EmailService, mock_post: AsyncMock, recipient: str) -> None:
    mock_post.return_value = _response(200, {"MessageID": "abc"})

    assert await service._send(recipient, "Subj", "<p>x</p>") is True
    mock_post.assert_called_once()


async def test_inactive_recipient_406_logs_warning_not_error(
    service: EmailService, mock_post: AsyncMock, caplog: pytest.LogCaptureFixture
) -> None:
    """Suppressed recipients are expected; they must not page #alerts."""
    mock_post.return_value = _response(
        422,
        {"ErrorCode": 406, "Message": "You tried to send to recipient(s) that have been marked as inactive."},
    )

    with caplog.at_level(logging.INFO, logger="backend.services.email_service"):
        assert await service._send("user@nomadkaraoke.com", "Subj", "<p>x</p>") is False
    assert not [r for r in caplog.records if r.levelno >= logging.ERROR]
    warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert any("406" in r.getMessage() for r in warnings)


@pytest.mark.parametrize(
    "status,body",
    [
        (422, {"ErrorCode": 300, "Message": "Invalid email request"}),
        (401, {"ErrorCode": 10, "Message": "Bad or missing API token"}),
    ],
)
async def test_other_postmark_errors_still_log_error(
    service: EmailService,
    mock_post: AsyncMock,
    caplog: pytest.LogCaptureFixture,
    status: int,
    body: dict[str, Any],
) -> None:
    mock_post.return_value = _response(status, body)

    with caplog.at_level(logging.INFO, logger="backend.services.email_service"):
        assert await service._send("user@nomadkaraoke.com", "Subj", "<p>x</p>") is False
    assert any(r.levelno == logging.ERROR for r in caplog.records)
