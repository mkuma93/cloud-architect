from unittest.mock import patch

from cloud_architect.assessment.access_approval import AccessReviewStore, access_admin, send_access_request


def test_service_routes_and_default(tmp_path):
    config = tmp_path / "config.yaml"
    config.write_text(
        "access_approval:\n  default_admin: admin@example.com\n"
        "  service_admins:\n    run.googleapis.com: run-owner@example.com\n"
    )
    assert access_admin(config, "run.googleapis.com") == "run-owner@example.com"
    assert access_admin(config, "storage.googleapis.com") == "admin@example.com"


def test_approval_link_is_single_use_and_decision_is_persistent(tmp_path):
    path = tmp_path / "review.sqlite3"
    store = AccessReviewStore(path)
    request, token = store.create("admin@example.com", "Review Cloud Run access")
    assert store.status(request) == "pending"
    assert store.pending_review(request) is None
    assert store.pending_review(token)["recipient"] == "admin@example.com"
    assert store.decide(token, "approved")
    assert AccessReviewStore(path).status(request) == "approved"
    assert not store.decide(token, "declined")
    assert store.pending_review(token) is None


def test_mail_uses_tls_and_configured_recipient(monkeypatch):
    monkeypatch.setenv("ACCESS_APPROVAL_SMTP_HOST", "smtp.example.com")
    monkeypatch.setenv("ACCESS_APPROVAL_SMTP_FROM", "app@example.com")
    monkeypatch.delenv("ACCESS_APPROVAL_SMTP_USER", raising=False)
    monkeypatch.delenv("ACCESS_APPROVAL_SMTP_PASSWORD", raising=False)
    with patch("cloud_architect.assessment.access_approval.smtplib.SMTP") as smtp:
        send_access_request("admin@example.com", "Review this request")
        relay = smtp.return_value.__enter__.return_value
        relay.starttls.assert_called_once()
        assert relay.send_message.call_args.args[0]["To"] == "admin@example.com"
