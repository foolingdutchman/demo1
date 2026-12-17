import os
import threading
import unittest
from unittest.mock import patch

import api_server
import db_manager
from fastapi_app.app import app, lifespan
from mail_server import mail_server


class LifecycleTests(unittest.IsolatedAsyncioTestCase):
    async def test_starts_and_stops_mail_poller(self):
        started = threading.Event()
        stopped = threading.Event()

        def poll(address, password, database, stop):
            started.set()
            stop.wait(5)
            stopped.set()

        with patch.dict(os.environ, {"MAIL_ADDRESS": "a", "MAIL_PASSWORD": "b"}), \
             patch.object(db_manager, "initialize_database") as initialize, \
             patch.object(db_manager, "purge_abandoned_financial_uploads") as purge, \
             patch.object(db_manager, "prepare_origin_certificate_reanalysis", return_value=[]), \
             patch.object(mail_server, "run_polling", side_effect=poll):
            async with lifespan(app):
                self.assertTrue(started.wait(5))
            self.assertTrue(stopped.is_set())
            initialize.assert_called_once()
            purge.assert_called_once()

    async def test_resumes_pending_document_analysis(self):
        resumed = threading.Event()
        pending = [(1, 2, 3)]

        def resume(documents, language):
            self.assertEqual(documents, pending)
            resumed.set()

        with patch.dict(os.environ, {"MAIL_ADDRESS": "", "MAIL_PASSWORD": ""}), \
             patch.object(db_manager, "initialize_database"), \
             patch.object(db_manager, "purge_abandoned_financial_uploads"), \
             patch.object(db_manager, "prepare_origin_certificate_reanalysis", return_value=pending), \
             patch.object(api_server, "resume_pending_document_analysis", side_effect=resume):
            async with lifespan(app):
                self.assertTrue(resumed.wait(5))
