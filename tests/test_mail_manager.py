from contextlib import closing
from email.message import EmailMessage
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

import db_manager
import mail_manager
from mail_server import mail_server


class MailManagerTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.database = Path(self.temp.name) / "mail.db"
        database_patch = patch.object(db_manager, "DATABASE_PATH", self.database)
        database_patch.start()
        self.addCleanup(database_patch.stop)
        with closing(sqlite3.connect(self.database)) as connection, connection:
            connection.execute(
                """CREATE TABLE users (
                   id INTEGER PRIMARY KEY, mail_address TEXT,
                   mail_address_verified INTEGER NOT NULL DEFAULT 0)"""
            )
            connection.execute("INSERT INTO users VALUES (1, 'old@example.com', 1)")
            connection.execute("INSERT INTO users VALUES (2, NULL, 0)")
            db_manager.initialize_mail_tables(connection)

    def request_code(self, user_id=1, address="new@example.com"):
        with patch.object(mail_manager, "send_verification_code") as send:
            mail_manager.request_verification(user_id, address)
        return send.call_args.args[1]

    def test_code_expires_is_rate_limited_and_never_stored_in_plaintext(self):
        code = self.request_code()
        with closing(sqlite3.connect(self.database)) as connection:
            salt, digest = connection.execute(
                "SELECT salt, code_hash FROM mail_verification_codes WHERE user_id = 1"
            ).fetchone()
            self.assertNotEqual(digest, code.encode())
            self.assertEqual(len(salt), 16)
        with self.assertRaises(mail_manager.MailError) as error:
            self.request_code()
        self.assertEqual(error.exception.status, 429)
        with closing(sqlite3.connect(self.database)) as connection, connection:
            connection.execute("UPDATE mail_verification_codes SET expires_at = 0")
        with self.assertRaises(mail_manager.MailError) as error:
            mail_manager.confirm_verification(1, code)
        self.assertEqual(error.exception.code, "mail_code_expired")
        with closing(sqlite3.connect(self.database)) as connection:
            self.assertEqual(connection.execute("SELECT mail_address FROM users WHERE id = 1").fetchone()[0], "old@example.com")

    def test_wrong_code_locks_challenge_without_changing_binding(self):
        code = self.request_code()
        wrong_code = "00000000" if code != "00000000" else "00000001"
        for _ in range(5):
            with self.assertRaises(mail_manager.MailError):
                mail_manager.confirm_verification(1, wrong_code)
        with self.assertRaises(mail_manager.MailError) as error:
            mail_manager.confirm_verification(1, code)
        self.assertEqual(error.exception.code, "mail_code_expired")
        with closing(sqlite3.connect(self.database)) as connection:
            self.assertEqual(connection.execute("SELECT mail_address FROM users WHERE id = 1").fetchone()[0], "old@example.com")

    def test_send_failure_keeps_old_binding_and_invalidates_pending_code(self):
        with patch.object(mail_manager, "send_verification_code", side_effect=OSError("failure")):
            with self.assertRaises(mail_manager.MailError) as error:
                mail_manager.request_verification(1, "new@example.com")
        self.assertEqual(error.exception.code, "mail_send_failed")
        with closing(sqlite3.connect(self.database)) as connection:
            self.assertEqual(connection.execute("SELECT mail_address FROM users WHERE id = 1").fetchone()[0], "old@example.com")
            self.assertEqual(connection.execute("SELECT COUNT(*) FROM mail_verification_codes").fetchone()[0], 0)
        with self.assertRaises(mail_manager.MailError) as error:
            self.request_code(address="different@example.com")
        self.assertEqual(error.exception.code, "mail_rate_limited")

    def test_existing_binding_remains_until_new_address_is_verified(self):
        for uid, sender in (("1", "old@example.com"), ("2", "new@example.com")):
            with closing(sqlite3.connect(self.database)) as connection, connection:
                connection.execute("UPDATE users SET mail_address = ? WHERE id = 1", (sender,))
            message = EmailMessage()
            message["From"] = sender
            message["Subject"] = sender
            message.set_content("body")
            mail_server.save_message(self.database, "inbox@example.com", "1", uid, message.as_bytes())
        with closing(sqlite3.connect(self.database)) as connection, connection:
            connection.execute("UPDATE users SET mail_address = 'old@example.com' WHERE id = 1")
        code = self.request_code()
        self.assertEqual([item["subject"] for item in mail_manager.list_emails(1)], ["old@example.com"])
        mail_manager.confirm_verification(1, code)
        self.assertEqual([item["subject"] for item in mail_manager.list_emails(1)], ["new@example.com"])

    def test_verification_code_is_delivered_through_configured_smtp(self):
        with patch.dict(mail_manager.os.environ, {
            "MAIL_ADDRESS": "inbox@example.com", "MAIL_PASSWORD": "authorization-code",
        }), patch.object(mail_manager.smtplib, "SMTP_SSL") as smtp:
            mail_manager.send_verification_code("new@example.com", "01234567")
        smtp.assert_called_once_with("smtp.126.com", 465, timeout=30)
        client = smtp.return_value.__enter__.return_value
        client.login.assert_called_once_with("inbox@example.com", "authorization-code")
        message = client.send_message.call_args.args[0]
        self.assertEqual(message["To"], "new@example.com")
        self.assertIn("01234567", message.get_content())

    def test_sender_must_be_single_valid_address_and_html_is_plain_text(self):
        self.assertEqual(db_manager.sender_address("One <one@example.com>, Two <two@example.com>"), "")
        self.assertEqual(db_manager.sender_address("invalid"), "")
        self.assertEqual(db_manager.sender_address("Someone <old@EXAMPLE.com>"), "old@example.com")
        message = EmailMessage()
        message["From"] = "Someone <old@EXAMPLE.com>"
        message["Subject"] = "HTML"
        message.set_content("<p>Hello</p><script>hidden</script><img src='http://example.test/x'>", subtype="html")
        mail_server.save_message(self.database, "inbox@example.com", "1", "1", message.as_bytes())
        email = mail_manager.get_email(1, mail_manager.list_emails(1)[0]["id"])
        self.assertEqual(email["body"], "Hello")
        self.assertNotIn("html", email)
        self.assertIsNone(mail_manager.get_email(2, email["id"]))
        message.replace_header("From", "OLD@example.com")
        self.assertFalse(mail_server.save_message(self.database, "inbox@example.com", "1", "2", message.as_bytes()))
        self.assertEqual(len(mail_manager.list_emails(1)), 1)

    def test_list_returns_each_attachment_only_for_matching_user(self):
        message = EmailMessage()
        message["From"] = "old@example.com"
        message.set_content("body")
        message.add_attachment(b"one", maintype="application", subtype="pdf", filename="one.pdf")
        message.add_attachment(b"two", maintype="application", subtype="octet-stream", filename="two.xlsx")
        mail_server.save_message(self.database, "inbox@example.com", "1", "3", message.as_bytes())

        listing = mail_manager.list_emails(1)
        self.assertEqual(len(listing), 1)
        self.assertEqual(listing[0]["attachment_count"], 2)
        self.assertEqual([item["filename"] for item in listing[0]["attachments"]], ["one.pdf", "two.xlsx"])
        self.assertEqual(mail_manager.list_emails(2), [])
        self.assertIsNone(mail_manager.get_attachment(2, listing[0]["id"], listing[0]["attachments"][0]["id"]))


if __name__ == "__main__":
    unittest.main()
