"""Route user-requested access reviews to a configured administrator."""

import os
import re
import secrets
import smtplib
import sqlite3
import ssl
from contextlib import closing
from email.message import EmailMessage
from hashlib import sha256
from pathlib import Path
from time import time
from urllib.parse import urlsplit

import yaml


def _email_address(value: object) -> str:
    if not isinstance(value, str) or not re.fullmatch(r"[^\s@,;<>]+@[^\s@,;<>]+\.[^\s@,;<>]+", value):
        raise ValueError("Configure a single valid email address for the administrator and sender.")
    return value


def access_admin(config: Path, service: str) -> str | None:
    """Read administrative routes from the app's config, never the assessed repo."""
    try:
        settings = yaml.safe_load(config.read_text(encoding="utf-8")) or {}
        approval = settings.get("access_approval") or {}
        owners = approval.get("service_admins") or {}
        recipient = owners.get(service, approval.get("default_admin"))
    except FileNotFoundError:
        return None
    except (OSError, yaml.YAMLError, AttributeError) as exc:
        raise ValueError("Check access_approval in the app's config.yaml.") from exc
    return _email_address(recipient) if recipient else None


def access_request_text(project: str, item: dict, status: str) -> str:
    return "\n".join((
        "A Cloud Architect AI user requested your review of this Google Cloud access requirement.",
        f"Project: {project}",
        f"Service or resource: {item.get('api_service') or item['resource']}",
        f"Identity: {item.get('iam_member') or item['identity']}",
        f"Requested access: {item['access_needed']}",
        f"IAM role: {item.get('iam_role') or 'Not specified'}",
        f"Scope: {item.get('iam_scope') or 'Not specified'}",
        f"Observed status: {status}",
        f"Reason: {item['rationale']}",
        "",
        "Open the review link in Cloud Architect AI to record your decision. The requester will verify the effective access in Google Cloud.",
    ))


def review_base_url() -> str:
    url = os.getenv("ACCESS_APPROVAL_APP_URL", "").rstrip("/")
    parts = urlsplit(url)
    if parts.scheme != "https" or not parts.hostname or parts.username or parts.query or parts.fragment:
        raise ValueError("Set ACCESS_APPROVAL_APP_URL to the app's reachable HTTPS address.")
    return url


class AccessReviewStore:
    """Persist admin decisions across browser sessions. Review links expire in 24 hours."""

    def __init__(self, path: Path):
        self.path = path

    def _connect(self):
        connection = sqlite3.connect(self.path)
        connection.row_factory = sqlite3.Row
        connection.execute("""
            CREATE TABLE IF NOT EXISTS access_review (
                id TEXT PRIMARY KEY, token_hash TEXT UNIQUE NOT NULL,
                recipient TEXT NOT NULL, body TEXT NOT NULL,
                expires REAL NOT NULL, status TEXT NOT NULL
            )
        """)
        return connection

    def create(self, recipient: str, body: str) -> tuple[str, str]:
        request_id, token = secrets.token_urlsafe(24), secrets.token_urlsafe(32)
        with closing(self._connect()) as db, db:
            db.execute("INSERT INTO access_review VALUES (?, ?, ?, ?, ?, 'pending')", (
                request_id, self._digest(token), recipient, body, time() + 86400,
            ))
        return request_id, token

    def status(self, request_id: str) -> str | None:
        with closing(self._connect()) as db:
            row = db.execute("SELECT status, expires FROM access_review WHERE id = ?", (request_id,)).fetchone()
        if row is None:
            return None
        return "expired" if row["status"] == "pending" and row["expires"] <= time() else row["status"]

    def pending_review(self, token: str) -> dict | None:
        with closing(self._connect()) as db:
            row = db.execute(
                "SELECT recipient, body FROM access_review WHERE token_hash = ? AND status = 'pending' AND expires > ?",
                (self._digest(token), time()),
            ).fetchone()
        return dict(row) if row else None

    def decide(self, token: str, decision: str) -> bool:
        if decision not in {"approved", "declined"}:
            raise ValueError("Choose approve or decline.")
        with closing(self._connect()) as db, db:
            change = db.execute(
                "UPDATE access_review SET status = ? WHERE token_hash = ? AND status = 'pending' AND expires > ?",
                (decision, self._digest(token), time()),
            )
            return change.rowcount == 1

    @staticmethod
    def _digest(token: str) -> str:
        return sha256(token.encode()).hexdigest()


def send_access_request(recipient: str, body: str) -> None:
    host = os.getenv("ACCESS_APPROVAL_SMTP_HOST")
    sender = os.getenv("ACCESS_APPROVAL_SMTP_FROM")
    if not host or not sender:
        raise ValueError("Set ACCESS_APPROVAL_SMTP_HOST and ACCESS_APPROVAL_SMTP_FROM on the app host.")
    user = os.getenv("ACCESS_APPROVAL_SMTP_USER")
    password = os.getenv("ACCESS_APPROVAL_SMTP_PASSWORD")
    if bool(user) != bool(password):
        raise ValueError("Configure both SMTP username and password, or leave both unset for a trusted relay.")
    message = EmailMessage()
    message["From"] = _email_address(sender)
    message["To"] = _email_address(recipient)
    message["Subject"] = "Cloud Architect AI: Google Cloud access review"
    message.set_content(body)
    try:
        with smtplib.SMTP(host, int(os.getenv("ACCESS_APPROVAL_SMTP_PORT", "587")), timeout=10) as relay:
            relay.starttls(context=ssl.create_default_context())
            if user:
                relay.login(user, password)
            relay.send_message(message)
    except (OSError, smtplib.SMTPException) as exc:
        raise RuntimeError("The email relay could not confirm delivery. Check its logs before retrying.") from exc
