import json
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

import httpx
from openpyxl import load_workbook

from workflows import document_graph as workflow
from workflows import nodes


class DocumentGraphTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        root = Path(self.temporary.name)
        self.database = root / "workflow.db"
        self.exports = root / "exports"
        self.database_patch = patch.object(workflow, "DATABASE_PATH", self.database)
        self.export_patch = patch.object(nodes, "EXPORT_DIRECTORY", self.exports)
        self.database_patch.start()
        self.export_patch.start()
        self.addCleanup(self.database_patch.stop)
        self.addCleanup(self.export_patch.stop)

    def test_image_workflow_saves_results_and_checkpoints(self):
        ocr = {
            "text": "BILL OF LADING\nBL NO: TEST1234",
            "pages": [{"page": 1, "items": []}],
        }
        qwen = {
            "document_type": "bill_of_lading", "fields": {"BL_NUMBER": "OTHER123"},
            "evidence_status": {"fields_without_evidence": []},
        }
        with patch("docs_analysis.image_analysis.extract_document_ocr_data", return_value=ocr), \
             patch("docs_analysis.llm.ollama_client.analyze_document_with_qwen", return_value=qwen):
            result = workflow.run_document_workflow(
                {"filename": "bill.PNG", "content": b"image"}, "test-image",
            )
        self.assertEqual(result["analysis"]["category"], "bill_of_lading")
        self.assertEqual(result["validation"]["status"], "needs_review")
        self.assertIn(
            {"type": "conflict", "field": "BL_NUMBER", "source": "qwen"},
            result["validation"]["issues"],
        )
        json_path = Path(result["exports"]["json"])
        excel_path = Path(result["exports"]["excel"])
        self.assertEqual(json.loads(json_path.read_text(encoding="utf-8"))["fields"]["BL_NUMBER"], "TEST1234")
        workbook = load_workbook(excel_path, read_only=True)
        self.addCleanup(workbook.close)
        self.assertEqual(workbook.sheetnames, ["Fields", "Document", "Validation"])
        with closing(sqlite3.connect(self.database)) as connection:
            self.assertEqual(connection.execute(
                "SELECT status FROM document_workflow_runs"
            ).fetchone(), ("complete",))
            self.assertGreater(connection.execute(
                "SELECT COUNT(*) FROM checkpoints"
            ).fetchone()[0], 1)

    def test_pdf_uses_existing_ocr_and_coo_parser(self):
        document = {
            "text": "CERTIFICATE OF ORIGIN", "pages": [], "ocr_pages": [],
            "page_count": 1, "text_source": "ocr",
        }
        with patch("docs_analysis.pdf_analysis.extract_pdf_ocr_document", return_value=document) as ocr, \
             patch("docs_analysis.image_analysis.extract_coo_document", return_value={
                 "pages": [{"document_type": "CERTIFICATE_OF_ORIGIN"}],
             }) as coo, \
             patch("docs_analysis.llm.ollama_client.analyze_document_with_qwen", return_value={
                 "document_type": "certificate_of_origin", "fields": {},
             }):
            result = workflow.run_document_workflow(
                {"filename": "origin.pdf", "content": b"pdf", "locale": "en"}, "test-pdf",
            )
        ocr.assert_called_once_with(b"pdf", "en")
        coo.assert_called_once_with(b"pdf", ".pdf")
        self.assertEqual(result["analysis"]["source"], "pdf")

    def test_qwen_failure_remains_reviewable(self):
        with patch("docs_analysis.image_analysis.extract_document_ocr_data", return_value={
            "text": "BILL OF LADING\nBL NO: TEST1234", "pages": [],
        }), patch("docs_analysis.llm.ollama_client.analyze_document_with_qwen",
                  side_effect=httpx.ConnectError("unavailable")):
            result = workflow.run_document_workflow(
                {"filename": "bill.png", "content": b"image"}, "test-qwen",
            )
        self.assertEqual(result["validation"]["qwen_status"], "failed")
        self.assertEqual(result["validation"]["status"], "needs_review")
        self.assertTrue(Path(result["exports"]["json"]).exists())

    def test_validation_reports_format_and_weight_conflicts(self):
        state = {
            "analysis": {
                "category": "bill_of_lading",
                "fields": {
                    "BL_NUMBER": "!",
                    "BL_NET_WEIGHT": "110",
                    "GROSS_WEIGHT": "100",
                    "WEIGHT_UNIT": "KGS",
                    "PACK_NUMBER": "1",
                    "PACK_UNIT": "BALES",
                },
            },
            "document": {"text": "BILL OF LADING", "pages": []},
        }
        with patch("docs_analysis.llm.ollama_client.analyze_document_with_qwen", return_value={
            "document_type": "bill_of_lading", "fields": {},
        }):
            issues = nodes._validate_document(state)["validation"]["issues"]
        self.assertIn({"type": "invalid_format", "field": "BL_NUMBER"}, issues)
        self.assertIn({
            "type": "conflict", "field": "BL_NET_WEIGHT",
            "detail": "net weight exceeds gross weight",
        }, issues)

    def test_failed_task_resumes_from_checkpoint(self):
        state = {"filename": "bill.png", "content": b"image"}
        with patch("docs_analysis.image_analysis.extract_document_ocr_data",
                   side_effect=RuntimeError("OCR failed")):
            with self.assertRaisesRegex(RuntimeError, "OCR failed"):
                workflow.run_document_workflow(state, "resume")
        with closing(sqlite3.connect(self.database)) as connection:
            task_id, status = connection.execute(
                "SELECT task_id, status FROM document_workflow_runs"
            ).fetchone()
        self.assertEqual(status, "failed")
        with patch("docs_analysis.image_analysis.extract_document_ocr_data", return_value={
            "text": "BILL OF LADING\nBL NO: TEST1234", "pages": [],
        }), patch("docs_analysis.llm.ollama_client.analyze_document_with_qwen", return_value={
            "document_type": "bill_of_lading", "fields": {},
        }):
            result = workflow.run_document_workflow(state, "resume")
        self.assertEqual(result["task_id"], task_id)
        with closing(sqlite3.connect(self.database)) as connection:
            self.assertEqual(connection.execute(
                "SELECT COUNT(*), status FROM document_workflow_runs"
            ).fetchone(), (1, "complete"))
            self.assertEqual(connection.execute(
                "SELECT status FROM document_workflow_attempts ORDER BY id"
            ).fetchall(), [("failed",), ("complete",)])

    def test_resume_after_export_failure_does_not_repeat_ocr(self):
        state = {"filename": "bill.png", "content": b"image"}
        with patch("docs_analysis.image_analysis.extract_document_ocr_data", return_value={
            "text": "BILL OF LADING\nBL NO: TEST1234", "pages": [],
        }) as ocr, patch("docs_analysis.llm.ollama_client.analyze_document_with_qwen", return_value={
            "document_type": "bill_of_lading", "fields": {},
        }) as qwen:
            with patch("openpyxl.workbook.workbook.Workbook.save", side_effect=OSError("disk full")):
                with self.assertRaisesRegex(OSError, "disk full"):
                    workflow.run_document_workflow(state, "resume-export")
            result = workflow.run_document_workflow(state, "resume-export")
        self.assertEqual(ocr.call_count, 1)
        self.assertEqual(qwen.call_count, 1)
        self.assertTrue(Path(result["exports"]["excel"]).exists())

    def test_text_and_spreadsheet_routes_remain_available(self):
        result = workflow.document_graph.invoke({"text": "BILL OF LADING\nBL NO: TEST1234"})
        self.assertEqual(result["analysis"]["fields"]["BL_NUMBER"], "TEST1234")
        with patch("docs_analysis.excel_analysis.build_excel_analysis", return_value={"category": "warehouse_manifest"}) as analyze:
            result = workflow.document_graph.invoke({"filename": "manifest.xlsx", "content": b"workbook"})
        self.assertEqual(result["analysis"]["category"], "warehouse_manifest")
        analyze.assert_called_once_with(b"workbook", "zh-CN")

    def test_completed_thread_does_not_reuse_previous_input(self):
        first = workflow.run_document_workflow({"text": "BILL OF LADING"}, "new-run")
        self.assertEqual(first["analysis"]["category"], "bill_of_lading")
        with patch("docs_analysis.image_analysis.extract_document_ocr_data", return_value={
            "text": "BILL OF LADING\nBL NO: TEST1234", "pages": [],
        }) as ocr, patch("docs_analysis.llm.ollama_client.analyze_document_with_qwen", return_value={
            "document_type": "bill_of_lading", "fields": {},
        }):
            second = workflow.run_document_workflow(
                {"filename": "bill.png", "content": b"image"}, "new-run",
            )
        ocr.assert_called_once()
        self.assertEqual(second["analysis"]["fields"]["BL_NUMBER"], "TEST1234")
        self.assertNotEqual(first["task_id"], second["task_id"])

    def test_rejects_unsupported_file_types(self):
        with self.assertRaisesRegex(ValueError, "Unsupported document extension"):
            workflow.document_graph.invoke({"filename": "notes.txt", "content": b"text"})


if __name__ == "__main__":
    unittest.main()
