from contextlib import closing
from email.message import EmailMessage
import hashlib
import hmac
from html.parser import HTMLParser
import os
import re
import secrets
import smtplib
import sqlite3
import time

import db_manager
from business_managers import mail_attachments


CODE_LIFETIME = 600
SEND_COOLDOWN = 60
MAX_ATTEMPTS = 5


class MailError(Exception):
    def __init__(self, status, code, message_key):
        super().__init__(code)
        self.status = status
        self.code = code
        self.message_key = message_key


def valid_address(address):
    return (
        len(address) <= 254
        and address.isascii()
        and re.fullmatch(
            r"[A-Za-z0-9.!#$%&'*+/=?^_`{|}~-]+@"
            r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?"
            r"(?:\.[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?)*",
            address,
        ) is not None
    )


def _code_hash(code, salt):
    return hashlib.pbkdf2_hmac("sha256", code.encode("utf-8"), salt, 120_000)


def send_verification_code(address, code, *, purpose="binding"):
    sender = os.environ.get("MAIL_ADDRESS", "").strip()
    password = os.environ.get("MAIL_PASSWORD", "").strip()
    if not sender or not password:
        raise MailError(503, "mail_not_configured", "mail.not_configured")
    message = EmailMessage()
    message["From"] = sender
    message["To"] = address
    message["X-Demo1-Verification"] = purpose
    message["Auto-Submitted"] = "auto-generated"
    if purpose == "key_view":
        message["Subject"] = "Mail reading key access code / 邮件读取密钥查看码"
        message.set_content(
            f"Your mail reading key access code is {code}. It expires in 10 minutes. "
            "Do not share this code.\n"
            f"您的邮件读取密钥查看码是 {code}，10 分钟内有效。请勿向他人提供此码。"
        )
    else:
        message["Subject"] = "Email verification code / 邮箱验证码"
        message.set_content(
            f"Your verification code is {code}. It expires in 10 minutes.\n"
            f"您的邮箱验证码是 {code}，10 分钟内有效。"
        )
    with smtplib.SMTP_SSL("smtp.126.com", 465, timeout=30) as client:
        client.login(sender, password)
        client.send_message(message)


def request_verification(user_id, address):
    address = address.strip()
    if not valid_address(address):
        raise MailError(400, "invalid_mail_address", "profile.invalid_mail_address")
    local, domain = address.rsplit("@", 1)
    address = f"{local}@{domain.lower()}"
    _request_code(user_id, address)


def request_key_view(user_id):
    _request_code(user_id, None)


def _request_code(user_id, address):
    key_view = address is None
    table = "mail_key_view_codes" if key_view else "mail_verification_codes"
    now = int(time.time())
    code = f"{secrets.randbelow(100_000_000):08d}"
    salt = secrets.token_bytes(16)
    digest = _code_hash(code, salt)
    with closing(sqlite3.connect(db_manager.DATABASE_PATH)) as connection, connection:
        connection.execute("BEGIN IMMEDIATE")
        fingerprint = None
        if key_view:
            owner = connection.execute(
                """SELECT mail_address, mail_read_key FROM users
                   WHERE id = ? AND mail_address_verified = 1 AND mail_read_key IS NOT NULL""",
                (user_id,),
            ).fetchone()
            if owner is None or not owner[0] or not owner[1]:
                raise MailError(409, "mail_verification_required", "mail.verification_required")
            address, fingerprint = owner[0], db_manager.mail_key_fingerprint(owner[1])
        connection.execute(
            "DELETE FROM mail_verification_rate_limits WHERE last_sent_at <= ?",
            (now - SEND_COOLDOWN,),
        )
        previous = connection.execute(
            "SELECT last_sent_at FROM mail_verification_user_rate_limits WHERE user_id = ?", (user_id,)
        ).fetchone()
        last_address = connection.execute(
            "SELECT last_sent_at FROM mail_verification_rate_limits WHERE address = ? COLLATE NOCASE",
            (address,),
        ).fetchone()
        if (previous and now - previous[0] < SEND_COOLDOWN) or (
            last_address and now - last_address[0] < SEND_COOLDOWN
        ):
            raise MailError(429, "mail_rate_limited", "mail.rate_limited")
        connection.execute(
            f"""INSERT INTO {table}
               (user_id, address, salt, code_hash, created_at, expires_at, attempts
                {', key_fingerprint' if key_view else ''})
               VALUES (?, ?, ?, ?, ?, ?, 0 {', ?' if key_view else ''})
               ON CONFLICT(user_id) DO UPDATE SET
               address = excluded.address, salt = excluded.salt,
               code_hash = excluded.code_hash, created_at = excluded.created_at,
               expires_at = excluded.expires_at, attempts = 0
               {', key_fingerprint = excluded.key_fingerprint' if key_view else ''}""",
            (user_id, address, salt, digest, now, now + CODE_LIFETIME,
             *((fingerprint,) if key_view else ())),
        )
        connection.execute(
            """INSERT INTO mail_verification_rate_limits (address, last_sent_at) VALUES (?, ?)
               ON CONFLICT(address) DO UPDATE SET last_sent_at = excluded.last_sent_at""",
            (address, now),
        )
        connection.execute(
            """INSERT INTO mail_verification_user_rate_limits (user_id, last_sent_at) VALUES (?, ?)
               ON CONFLICT(user_id) DO UPDATE SET last_sent_at = excluded.last_sent_at""",
            (user_id, now),
        )
    try:
        if key_view:
            send_verification_code(address, code, purpose="key_view")
        else:
            send_verification_code(address, code)
    except (MailError, smtplib.SMTPException, OSError) as exc:
        with closing(sqlite3.connect(db_manager.DATABASE_PATH)) as connection, connection:
            connection.execute(
                f"DELETE FROM {table} WHERE user_id = ? AND code_hash = ?",
                (user_id, digest),
            )
        if isinstance(exc, MailError):
            raise
        raise MailError(502, "mail_send_failed", "mail.send_failed") from exc


def _consume_code(connection, table, user_id, code):
    now = int(time.time())
    row = connection.execute(
        f"""SELECT address, salt, code_hash, expires_at, attempts,
                   {'key_fingerprint' if table == 'mail_key_view_codes' else 'NULL'}
            FROM {table} WHERE user_id = ?""",
        (user_id,),
    ).fetchone()
    if row is None or row[3] <= now:
        connection.execute(f"DELETE FROM {table} WHERE user_id = ?", (user_id,))
        return None, MailError(400, "mail_code_expired", "mail.code_expired")
    if not re.fullmatch(r"[0-9]{8}", code) or not hmac.compare_digest(
        _code_hash(code, row[1]), row[2]
    ):
        if row[4] + 1 >= MAX_ATTEMPTS:
            connection.execute(f"DELETE FROM {table} WHERE user_id = ?", (user_id,))
        else:
            connection.execute(
                f"UPDATE {table} SET attempts = attempts + 1 WHERE user_id = ?", (user_id,)
            )
        return None, MailError(400, "mail_code_invalid", "mail.code_invalid")
    connection.execute(f"DELETE FROM {table} WHERE user_id = ?", (user_id,))
    return row, None


def confirm_verification(user_id, code):
    error = None
    with closing(sqlite3.connect(db_manager.DATABASE_PATH)) as connection, connection:
        connection.execute("BEGIN IMMEDIATE")
        row, error = _consume_code(connection, "mail_verification_codes", user_id, code)
        if error is None:
            owner = connection.execute(
                """SELECT id FROM users WHERE mail_address = ? COLLATE NOCASE
                   AND mail_address_verified = 1 AND id != ?""",
                (row[0], user_id),
            ).fetchone()
            if owner:
                error = MailError(409, "mail_already_bound", "mail.already_bound")
            else:
                previous = connection.execute(
                    "SELECT mail_address, mail_address_verified, mail_read_key FROM users WHERE id = ?",
                    (user_id,),
                ).fetchone()
                if previous is None:
                    raise MailError(404, "mail_not_found", "mail.not_found")
                key = (previous[2] if previous[0] == row[0] and previous[1] and previous[2]
                       else secrets.token_urlsafe(32))
                connection.execute(
                    "UPDATE users SET mail_address = ?, mail_address_verified = 1, mail_read_key = ? WHERE id = ?",
                    (row[0], key, user_id),
                )
                connection.execute("DELETE FROM mail_key_view_codes WHERE user_id = ?", (user_id,))
    if error is not None:
        raise error


def confirm_key_view(user_id, code):
    key = None
    with closing(sqlite3.connect(db_manager.DATABASE_PATH)) as connection, connection:
        connection.execute("BEGIN IMMEDIATE")
        row, error = _consume_code(connection, "mail_key_view_codes", user_id, code)
        if error is None:
            owner = connection.execute(
                """SELECT mail_address, mail_read_key FROM users
                   WHERE id = ? AND mail_address_verified = 1""", (user_id,),
            ).fetchone()
            if (owner is None or owner[0] != row[0] or not owner[1]
                    or db_manager.mail_key_fingerprint(owner[1]) != row[5]):
                error = MailError(400, "mail_code_expired", "mail.code_expired")
            else:
                key = owner[1]
    if error is not None:
        raise error
    return key


def list_emails(user_id):
    with closing(sqlite3.connect(db_manager.DATABASE_PATH)) as connection:
        rows = connection.execute(
            """SELECT e.id, e.sender, e.subject, e.sent_at, e.received_at,
                      (SELECT COUNT(*) FROM received_email_attachments a
                       WHERE a.email_id = e.id AND a.owner_user_id = u.id),
                      e.attachment_key_verified, e.attachment_key_fingerprint, u.mail_read_key
               FROM received_emails e JOIN users u
                 ON e.sender_address = u.mail_address COLLATE BINARY
               WHERE u.id = ? AND u.mail_address_verified = 1
               ORDER BY e.id DESC""",
            (user_id,),
        ).fetchall()
        by_email = mail_attachments.metadata(connection, user_id)
    return [
        {
            **dict(zip(("id", "sender", "subject", "sent_at", "received_at", "attachment_count"), row)),
            "attachments": by_email.get(row[0], []),
            "attachments_authorized": bool(row[6] and row[8] and row[7] == db_manager.mail_key_fingerprint(row[8])),
        }
        for row in rows
    ]


class _HTMLText(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.parts = []
        self.hidden = 0

    def handle_starttag(self, tag, attrs):
        if tag in {"script", "style", "head"}:
            self.hidden += 1
        elif not self.hidden and tag in {"br", "p", "div", "li", "tr"}:
            self.parts.append("\n")

    def handle_endtag(self, tag):
        if tag in {"script", "style", "head"} and self.hidden:
            self.hidden -= 1
        elif not self.hidden and tag in {"p", "div", "li", "tr"}:
            self.parts.append("\n")

    def handle_data(self, data):
        if not self.hidden:
            self.parts.append(data)


def plain_mail_body(text, html):
    if text is not None:
        return text
    if html is not None:
        parser = _HTMLText()
        parser.feed(html)
        return "".join(parser.parts).strip()
    return ""


def get_email(user_id, email_id):
    with closing(sqlite3.connect(db_manager.DATABASE_PATH)) as connection:
        row = connection.execute(
            """SELECT e.id, e.sender, e.subject, e.sent_at, e.body_text, e.body_html,
                      e.attachment_key_verified, e.attachment_key_fingerprint, u.mail_read_key
               FROM received_emails e JOIN users u
                 ON e.sender_address = u.mail_address COLLATE BINARY
               WHERE u.id = ? AND u.mail_address_verified = 1 AND e.id = ?""",
            (user_id, email_id),
        ).fetchone()
        if row is None:
            return None
        attachments = mail_attachments.metadata(connection, user_id, email_id).get(email_id, [])
    body = plain_mail_body(row[4], row[5])
    if row[8]:
        body = body.replace(row[8], "[REDACTED]")
    return {
        "id": row[0], "sender": row[1], "subject": row[2], "sent_at": row[3],
        "body": body or "", "attachments": attachments,
        "attachments_authorized": bool(row[6] and row[8] and row[7] == db_manager.mail_key_fingerprint(row[8])),
    }


def get_attachment(user_id, email_id, attachment_id):
    with closing(sqlite3.connect(db_manager.DATABASE_PATH)) as connection:
        return connection.execute(
            """SELECT a.filename, a.content
               FROM received_email_attachments a
               JOIN received_emails e ON e.id = a.email_id
               JOIN users u ON e.sender_address = u.mail_address COLLATE BINARY
               WHERE u.id = ? AND a.owner_user_id = u.id
                 AND u.mail_address_verified = 1 AND e.id = ? AND a.id = ?""",
            (user_id, email_id, attachment_id),
        ).fetchone()
