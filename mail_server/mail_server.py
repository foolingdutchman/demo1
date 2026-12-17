"""Poll a mailbox and save unread messages to the application's database."""

from contextlib import closing
from email import policy
from email.errors import MessageError
from email.parser import BytesParser
import imaplib
import logging
import os
from pathlib import Path
import sqlite3
import threading
import time

import db_manager
import local_environment
from business_managers import mail_manager


LOGGER = logging.getLogger(__name__)
ENV_PATH = Path(__file__).resolve().parent.parent / ".env"
INTERVAL_SECONDS = 30 * 60
IMAP_HOST = "imap.126.com"


def initialize_mail_tables(connection):
    db_manager.initialize_mail_tables(connection)


def attachment_parts(message):
    if message.get_content_disposition() == "attachment" or message.get_filename():
        yield message
    elif message.is_multipart():
        for part in message.iter_parts():
            yield from attachment_parts(part)


def save_message(database_path, mailbox, uid_validity, uid, raw_message):
    message = BytesParser(policy=policy.default).parsebytes(raw_message)
    if message.get("X-Demo1-Verification"):
        return False
    from_headers = message.get_all("From", [])
    sender = str(from_headers[0]) if len(from_headers) == 1 else ""
    address = db_manager.sender_address(sender)
    with closing(sqlite3.connect(database_path)) as connection, connection:
        connection.execute("BEGIN IMMEDIATE")
        owner = connection.execute(
            """SELECT id, mail_read_key FROM users
               WHERE mail_address = ? COLLATE BINARY AND mail_address_verified = 1""",
            (address,),
        ).fetchone()
        if not owner:
            return False
        text = message.get_body(preferencelist=("plain",))
        html = message.get_body(preferencelist=("html",))
        if text is not None and text.get_filename():
            text = None
        if html is not None and html.get_filename():
            html = None
        body_text = text.get_content() if text else None
        body_html = html.get_content() if html else None
        key = owner[1]
        verified = bool(key) and any(
            key in body for body in (
                body_text or "", mail_manager.plain_mail_body(None, body_html),
            )
        )
        subject = str(message.get("Subject", ""))
        if key:
            subject = subject.replace(key, "[REDACTED]")
        if verified:
            body_text = mail_manager.plain_mail_body(body_text, body_html).replace(key, "[REDACTED]")
            body_html = None
        cursor = connection.execute(
            """INSERT INTO received_emails
                (mailbox, uid_validity, uid, sender, sender_address, subject, sent_at, body_text, body_html,
                 attachment_key_verified, attachment_key_fingerprint)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(mailbox, uid_validity, uid) DO NOTHING""",
            (
                mailbox, uid_validity, uid, sender, address,
                subject, str(message.get("Date", "")), body_text, body_html,
                int(verified), db_manager.mail_key_fingerprint(key) if verified else None,
            ),
        )
        if not cursor.rowcount:
            return True
        if not verified:
            return True
        for part in attachment_parts(message):
            payload = part.get_payload(decode=True)
            if payload is None and part.get_content_type() == "message/rfc822":
                nested = part.get_payload()
                if isinstance(nested, list) and len(nested) == 1:
                    payload = nested[0].as_bytes(policy=policy.default)
            if payload is None:
                raise ValueError("Cannot decode email attachment")
            connection.execute(
                """INSERT INTO received_email_attachments
                    (email_id, filename, content_type, content, owner_user_id) VALUES (?, ?, ?, ?, ?)""",
                (cursor.lastrowid, part.get_filename(), part.get_content_type(), payload, owner[0]),
            )
        return True


def require_ok(result, operation):
    status, data = result
    if status != "OK":
        raise RuntimeError(f"IMAP {operation} failed: {status}")
    return data


def poll_mailbox(address, password, database_path, stop_event=None):
    with imaplib.IMAP4_SSL(IMAP_HOST, 993, timeout=30) as client:
        require_ok(client.login(address, password), "login")
        # 126 Mail requires IMAP ID before selecting a mailbox; imaplib lacks an ID method.
        imaplib.Commands.setdefault("ID", ("AUTH", "SELECTED"))
        require_ok(
            client._simple_command(
                "ID", '("name" "demo1" "version" "1.0" "vendor" "demo1")'
            ),
            "client identification",
        )
        require_ok(client.select("INBOX"), "select inbox")
        _, uid_validity = client.response("UIDVALIDITY")
        if not uid_validity or not uid_validity[0] or not uid_validity[0].isdigit():
            raise RuntimeError("IMAP server did not provide UIDVALIDITY")
        validity = uid_validity[0].decode("ascii")
        result = require_ok(client.uid("search", None, "UNSEEN"), "search")
        if not result or result[0] is None:
            raise RuntimeError("IMAP search returned no response")
        for uid_bytes in result[0].split():
            if stop_event is not None and stop_event.is_set():
                return
            if not uid_bytes.isdigit():
                raise RuntimeError("IMAP search returned an invalid UID")
            uid = uid_bytes.decode("ascii")
            data = require_ok(client.uid("fetch", uid, "(BODY.PEEK[])"), "fetch")
            messages = [item[1] for item in data if isinstance(item, tuple)]
            if len(messages) != 1 or not isinstance(messages[0], bytes):
                raise RuntimeError(f"IMAP fetch returned an invalid message for UID {uid}")
            saved = save_message(database_path, address, validity, uid, messages[0])
            require_ok(client.uid("store", uid, "+FLAGS.SILENT", r"(\Seen)"), "mark read")
            LOGGER.info("%s email UID %s and marked it as read", "Saved" if saved else "Skipped", uid)


def run_polling(address, password, database_path, stop_event):
    while not stop_event.is_set():
        start = time.monotonic()
        try:
            with closing(sqlite3.connect(database_path)) as connection, connection:
                initialize_mail_tables(connection)
            poll_mailbox(address, password, database_path, stop_event)
        except (imaplib.IMAP4.error, OSError, sqlite3.Error, ValueError, RuntimeError, LookupError, MessageError):
            LOGGER.exception("Mailbox polling failed; will retry next cycle")
        try:
            from business_managers import mail_attachments
            mail_attachments.process_pending(database_path, stop_event)
        except sqlite3.Error:
            LOGGER.exception("Could not process saved email attachments")
        stop_event.wait(max(0, INTERVAL_SECONDS - (time.monotonic() - start)))


def main():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    local_environment.load_local_environment(ENV_PATH)
    address = os.environ.get("MAIL_ADDRESS", "").strip()
    password = os.environ.get("MAIL_PASSWORD", "").strip()
    if not address or not password:
        raise ValueError("MAIL_ADDRESS and MAIL_PASSWORD must be configured")
    run_polling(address, password, db_manager.DATABASE_PATH, threading.Event())


if __name__ == "__main__":
    main()
