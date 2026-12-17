from email.message import EmailMessage
import asyncio
from contextlib import closing
from http.client import HTTPConnection
from pathlib import Path
import socket
import sqlite3
import tempfile
import threading
import time
import unittest
from unittest.mock import Mock, patch

import api_server
import uvicorn
from fastapi_app.app import app, lifespan
from mail_server import mail_server


class FakeIMAP:
    def __init__(self, raw_message):
        self.raw_message = raw_message
        self.calls = []
        self.store_status = "OK"

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def login(self, address, password):
        self.calls.append(("login", address, password))
        return "OK", [b"logged in"]

    def select(self, mailbox):
        self.calls.append(("select", mailbox))
        return "OK", [b"1"]

    def _simple_command(self, command, *args):
        self.calls.append((command, *args))
        return "OK", [b"identified"]

    def response(self, code):
        return code, [b"123"]

    def uid(self, command, *args):
        self.calls.append((command, *args))
        if command == "search":
            return "OK", [b"7"]
        if command == "fetch":
            return "OK", [(b"message", self.raw_message), b")"]
        if command == "store":
            return self.store_status, [b"result"]
        raise AssertionError(command)


class MailServerTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.db = Path(self.temp.name) / "mail.db"
        with closing(sqlite3.connect(self.db)) as connection, connection:
            connection.execute(
                """CREATE TABLE users (
                   id INTEGER PRIMARY KEY, mail_address TEXT,
                   mail_address_verified INTEGER NOT NULL DEFAULT 0)"""
            )
            connection.execute("INSERT INTO users VALUES (1, 'sender@example.com', 1)")
            mail_server.initialize_mail_tables(connection)
            self.read_key = connection.execute("SELECT mail_read_key FROM users WHERE id=1").fetchone()[0]
        message = EmailMessage()
        message["From"] = "Example <sender@example.com>"
        message["Subject"] = "测试邮件"
        message.set_content("邮件正文\n" + self.read_key)
        message.add_alternative("<p>邮件正文</p>", subtype="html")
        message.add_attachment(
            b"attachment data", maintype="application", subtype="octet-stream",
            filename="test.bin",
        )
        self.client = FakeIMAP(message.as_bytes())

    def poll(self):
        with patch.object(mail_server.imaplib, "IMAP4_SSL", return_value=self.client) as connect:
            mail_server.poll_mailbox("user@example.com", "secret", self.db)
        connect.assert_called_once_with("imap.126.com", 993, timeout=30)

    def test_saves_message_and_attachment_before_marking_read(self):
        self.poll()
        self.assertLess(
            next(index for index, call in enumerate(self.client.calls) if call[0] == "ID"),
            next(index for index, call in enumerate(self.client.calls) if call[0] == "select"),
        )
        self.assertIn(("fetch", "7", "(BODY.PEEK[])"), self.client.calls)
        self.assertIn(("store", "7", "+FLAGS.SILENT", r"(\Seen)"), self.client.calls)
        with closing(sqlite3.connect(self.db)) as connection:
            row = connection.execute(
                "SELECT sender, subject, body_text, body_html FROM received_emails"
            ).fetchone()
            attachment = connection.execute(
                "SELECT filename, content_type, content FROM received_email_attachments"
            ).fetchone()
        self.assertEqual(row[0], "Example <sender@example.com>")
        self.assertEqual(row[1], "测试邮件")
        self.assertIn("邮件正文", row[2])
        self.assertIsNone(row[3])
        self.assertNotIn(self.read_key, row[2])
        self.assertEqual(attachment, ("test.bin", "application/octet-stream", b"attachment data"))

    def test_identification_failure_stops_before_selecting_inbox(self):
        self.client._simple_command = lambda *args: ("NO", [b"failed"])
        with self.assertRaisesRegex(RuntimeError, "client identification"):
            self.poll()
        self.assertFalse(any(call[0] == "select" for call in self.client.calls))

    def test_failed_mark_is_retried_without_duplicate_data(self):
        self.client.store_status = "NO"
        with self.assertRaisesRegex(RuntimeError, "mark read"):
            self.poll()
        self.client.store_status = "OK"
        self.poll()
        with closing(sqlite3.connect(self.db)) as connection:
            self.assertEqual(connection.execute("SELECT COUNT(*) FROM received_emails").fetchone()[0], 1)
            self.assertEqual(connection.execute("SELECT COUNT(*) FROM received_email_attachments").fetchone()[0], 1)

    def test_database_failure_does_not_mark_read(self):
        with patch.object(mail_server, "save_message", side_effect=sqlite3.OperationalError("disk full")):
            with self.assertRaises(sqlite3.OperationalError):
                self.poll()
        self.assertFalse(any(call[0] == "store" for call in self.client.calls))

    def test_unverified_sender_is_marked_read_without_storing_content(self):
        with closing(sqlite3.connect(self.db)) as connection, connection:
            connection.execute("UPDATE users SET mail_address_verified = 0")
        self.poll()
        self.assertIn(("store", "7", "+FLAGS.SILENT", r"(\Seen)"), self.client.calls)
        with closing(sqlite3.connect(self.db)) as connection:
            self.assertEqual(connection.execute("SELECT COUNT(*) FROM received_emails").fetchone()[0], 0)
            self.assertEqual(connection.execute("SELECT COUNT(*) FROM received_email_attachments").fetchone()[0], 0)

    def test_missing_wrong_subject_or_attachment_only_key_never_saves_attachments(self):
        for label in ("missing", "wrong", "subject", "attachment"):
            message = EmailMessage()
            message["From"] = "sender@example.com"
            message["Subject"] = self.read_key if label == "subject" else label
            message.set_content("wrong-key" if label == "wrong" else "body")
            message.add_attachment(
                self.read_key.encode(), maintype="text", subtype="plain", filename="key.txt",
            )
            with patch.object(mail_server, "attachment_parts", side_effect=AssertionError("Must not read attachments")):
                self.assertTrue(mail_server.save_message(self.db, "inbox", "1", label, message.as_bytes()))
        with closing(sqlite3.connect(self.db)) as c:
            self.assertEqual(c.execute("SELECT count(*) FROM received_emails").fetchone()[0], 4)
            self.assertEqual(c.execute("SELECT count(*) FROM received_email_attachments").fetchone()[0], 0)
            self.assertEqual(c.execute("SELECT sum(attachment_key_verified) FROM received_emails").fetchone()[0], 0)

    def test_html_body_accepts_visible_key_but_redacts_it_from_storage(self):
        message = EmailMessage()
        message["From"] = "sender@example.com"
        encoded_key = "".join(f"&#{ord(char)};" for char in self.read_key)
        message.set_content(f"<p>body {encoded_key}</p>", subtype="html")
        message.add_attachment(b"pdf", maintype="application", subtype="pdf", filename="file.pdf")
        mail_server.save_message(self.db, "inbox", "1", "html", message.as_bytes())
        with closing(sqlite3.connect(self.db)) as c:
            body, html, verified = c.execute("SELECT body_text, body_html, attachment_key_verified FROM received_emails").fetchone()
            self.assertEqual(verified, 1)
            self.assertNotIn(self.read_key, body)
            self.assertNotIn(encoded_key, body)
            self.assertIsNone(html)
            self.assertEqual(c.execute("SELECT count(*) FROM received_email_attachments").fetchone()[0], 1)

    def test_rejected_email_still_marks_read_and_internal_codes_are_not_saved(self):
        message = EmailMessage()
        message["From"] = "sender@example.com"
        message.set_content("no key")
        message.add_attachment(b"pdf", maintype="application", subtype="pdf", filename="file.pdf")
        self.client = FakeIMAP(message.as_bytes())
        self.poll()
        self.assertIn(("store", "7", "+FLAGS.SILENT", r"(\Seen)"), self.client.calls)
        message["X-Demo1-Verification"] = "key_view"
        self.assertFalse(mail_server.save_message(self.db, "inbox", "1", "code", message.as_bytes()))
        with closing(sqlite3.connect(self.db)) as c:
            self.assertEqual(c.execute("SELECT count(*) FROM received_emails").fetchone()[0], 1)
            self.assertEqual(c.execute("SELECT count(*) FROM received_email_attachments").fetchone()[0], 0)

    def test_attachment_write_failure_rolls_back_message(self):
        with closing(sqlite3.connect(self.db)) as connection, connection:
            mail_server.initialize_mail_tables(connection)
            connection.execute(
                """CREATE TRIGGER reject_attachment BEFORE INSERT ON received_email_attachments
                   BEGIN SELECT RAISE(ABORT, 'attachment failed'); END"""
            )
        with self.assertRaises(sqlite3.IntegrityError):
            self.poll()
        with closing(sqlite3.connect(self.db)) as connection:
            self.assertEqual(connection.execute("SELECT COUNT(*) FROM received_emails").fetchone()[0], 0)
        self.assertFalse(any(call[0] == "store" for call in self.client.calls))

    def test_missing_uid_validity_stops_before_marking_read(self):
        self.client.response = lambda code: (code, [None])
        with self.assertRaisesRegex(RuntimeError, "UIDVALIDITY"):
            self.poll()
        self.assertFalse(any(call[0] == "store" for call in self.client.calls))

    def test_polling_starts_immediately_and_waits_for_next_interval(self):
        stop = Mock()
        stop.is_set.side_effect = [False, True]
        with patch.object(mail_server, "poll_mailbox") as poll, \
             patch("business_managers.mail_attachments.process_pending") as process, \
             patch.object(mail_server.time, "monotonic", side_effect=[100, 105]):
            mail_server.run_polling("a", "b", self.db, stop)
        poll.assert_called_once_with("a", "b", self.db, stop)
        process.assert_called_once_with(self.db, stop)
        stop.wait.assert_called_once_with(1795)

    def test_saved_attachments_are_processed_even_when_mailbox_is_unavailable(self):
        stop = Mock()
        stop.is_set.side_effect = [False, True]
        with patch.object(mail_server, "poll_mailbox", side_effect=OSError("offline")), \
             patch("business_managers.mail_attachments.process_pending") as process, \
             self.assertLogs(mail_server.LOGGER, level="ERROR"):
            mail_server.run_polling("a", "b", self.db, stop)
        process.assert_called_once_with(self.db, stop)

    def test_api_starts_and_stops_mail_worker(self):
        polled = threading.Event()
        async def run_lifespan():
            async with lifespan(app):
                self.assertTrue(polled.wait(5))

        with patch.dict(api_server.os.environ, {"MAIL_ADDRESS": "a", "MAIL_PASSWORD": "b"}, clear=True), \
             patch.object(api_server.db_manager, "DATABASE_PATH", self.db), \
             patch.object(api_server.db_manager, "initialize_database"), \
             patch.object(api_server.db_manager, "purge_abandoned_financial_uploads"), \
             patch.object(api_server.db_manager, "prepare_origin_certificate_reanalysis", return_value=[]), \
             patch.object(mail_server, "poll_mailbox", side_effect=lambda *args: polled.set()) as poll:
            asyncio.run(run_lifespan())
        poll.assert_called_once()
        self.assertEqual(poll.call_args.args[:3], ("a", "b", self.db))
        self.assertTrue(poll.call_args.args[3].is_set())

    def test_api_without_mail_credentials_still_serves(self):
        async def run_lifespan():
            async with lifespan(app):
                pass

        with patch.dict(api_server.os.environ, {}, clear=True), \
             patch.object(api_server.db_manager, "initialize_database"), \
             patch.object(api_server.db_manager, "purge_abandoned_financial_uploads"), \
             patch.object(api_server.db_manager, "prepare_origin_certificate_reanalysis", return_value=[]), \
             patch.object(mail_server, "run_polling") as worker, \
             self.assertLogs(level="WARNING") as logs:
            asyncio.run(run_lifespan())
        self.assertIn("Mail polling disabled", logs.output[0])
        worker.assert_not_called()

    def test_api_responds_while_mail_poll_is_running(self):
        listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        port = listener.getsockname()[1]
        server = uvicorn.Server(uvicorn.Config(app, log_level="error"))
        polling = threading.Event()
        release = threading.Event()

        def wait_for_release(*args):
            polling.set()
            release.wait(5)

        with patch.dict(api_server.os.environ, {"MAIL_ADDRESS": "a", "MAIL_PASSWORD": "b"}, clear=True), \
             patch.object(api_server.db_manager, "DATABASE_PATH", self.db), \
             patch.object(api_server.db_manager, "initialize_database"), \
             patch.object(api_server.db_manager, "purge_abandoned_financial_uploads"), \
             patch.object(api_server.db_manager, "prepare_origin_certificate_reanalysis", return_value=[]), \
             patch.object(mail_server, "poll_mailbox", side_effect=wait_for_release):
            thread = threading.Thread(target=server.run, kwargs={"sockets": [listener]})
            thread.start()
            try:
                self.assertTrue(polling.wait(5))
                deadline = time.monotonic() + 5
                while not server.started and time.monotonic() < deadline:
                    time.sleep(0.01)
                self.assertTrue(server.started)
                with closing(HTTPConnection("127.0.0.1", port, timeout=5)) as connection:
                    connection.request("GET", "/api/health")
                    response = connection.getresponse()
                    self.assertEqual(response.status, 200)
            finally:
                release.set()
                server.should_exit = True
                thread.join(5)
                listener.close()
        self.assertFalse(thread.is_alive())

    def test_polling_error_is_logged_and_worker_can_stop(self):
        stop = threading.Event()

        def fail_poll(*args):
            stop.set()
            raise OSError("network failure")

        with patch.object(mail_server, "poll_mailbox", side_effect=fail_poll), \
             self.assertLogs(mail_server.LOGGER, level="ERROR") as logs:
            mail_server.run_polling("a", "b", self.db, stop)
        self.assertIn("Mailbox polling failed", logs.output[0])


if __name__ == "__main__":
    unittest.main()
