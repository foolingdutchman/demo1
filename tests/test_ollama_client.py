import json
import os
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace
from unittest.mock import patch

from pydantic import ValidationError

from docs_analysis.llm import ollama_client


class OllamaClientTests(unittest.TestCase):
    def test_local_client_bypasses_proxy(self):
        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                length = int(self.headers["Content-Length"])
                self.rfile.read(length)
                response = json.dumps({
                    "model": "qwen3:4b", "done": True,
                    "message": {"role": "assistant", "content": "OK"},
                }).encode()
                self.send_response(200)
                self.send_header("Content-Length", str(len(response)))
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(response)

            def log_message(self, format, *args):
                pass

        with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
            worker = threading.Thread(target=server.serve_forever, daemon=True)
            worker.start()
            try:
                env = {
                    "OLLAMA_HOST": f"http://127.0.0.1:{server.server_port}",
                    "HTTP_PROXY": "http://127.0.0.1:1",
                    "HTTPS_PROXY": "http://127.0.0.1:1",
                    "ALL_PROXY": "http://127.0.0.1:1",
                    "NO_PROXY": "",
                    "http_proxy": "http://127.0.0.1:1",
                    "https_proxy": "http://127.0.0.1:1",
                    "all_proxy": "http://127.0.0.1:1",
                    "no_proxy": "",
                }
                with patch.dict(os.environ, env):
                    client = ollama_client._create_client()
                    result = client.chat(model="qwen3:4b", messages=[
                        {"role": "user", "content": "test"},
                    ])
                self.assertEqual(result.message.content, "OK")
            finally:
                server.shutdown()
                worker.join()

    def test_remote_client_keeps_proxy_configuration(self):
        with patch.dict(os.environ, {"OLLAMA_HOST": "http://example.test:11434"}), \
             patch.object(ollama_client, "Client") as client:
            ollama_client._create_client()
        client.assert_called_once_with(host="http://example.test:11434", trust_env=True)

    def test_sends_ocr_tables_and_layout_and_returns_validated_json(self):
        response_json = {
            "document_type": "commercial_invoice",
            "confidence": 0.96,
            "fields": {"invoice_number": "INV-100"},
            "field_evidence": {"invoice_number": "Invoice No: INV-100"},
            "line_items": [],
        }
        pages = [{
            "page": 1,
            "items": [{"text": "Invoice No: INV-100", "bbox": [1, 2, 3, 4]}],
            "blocks": [{"role": "title", "text": "COMMERCIAL INVOICE"}],
            "tables": [{"rows": [{"text": "Cotton | 10"}]}],
            "visual_regions": [{"type": "stamp", "bbox": [4, 5, 6, 7]}],
            "review_crops": [{"image": "must-not-be-sent"}],
        }]
        with patch.object(
            ollama_client,
            "chat",
            return_value=SimpleNamespace(
                message=SimpleNamespace(content=json.dumps(response_json))
            ),
        ) as chat:
            result = ollama_client.analyze_document_with_qwen(
                "COMMERCIAL INVOICE\nInvoice No: INV-100",
                pages=pages,
            )

        self.assertEqual(result, {
            **response_json,
            "evidence_status": {
                "fields_without_evidence": [],
                "evidence_without_field": [],
            },
        })
        call = chat.call_args.kwargs
        self.assertEqual(call["model"], "qwen3:4b")
        self.assertEqual(call["options"], {"temperature": 0})
        context = json.loads(call["messages"][1]["content"])
        self.assertEqual(context["ocr_text"], "COMMERCIAL INVOICE\nInvoice No: INV-100")
        self.assertEqual(context["tables"][0]["table"], pages[0]["tables"][0])
        self.assertEqual(context["pages"][0]["blocks"], pages[0]["blocks"])
        self.assertEqual(context["pages"][0]["visual_regions"], pages[0]["visual_regions"])
        self.assertNotIn("review_crops", context["pages"][0])

    def test_rejects_model_output_outside_the_document_schema(self):
        with patch.object(
            ollama_client,
            "chat",
            return_value=SimpleNamespace(
                message=SimpleNamespace(content='{"document_type":"other"}')
            ),
        ):
            with self.assertRaises(ValidationError):
                ollama_client.analyze_document_with_qwen("some OCR")

    def test_accepts_additional_fields_with_matching_evidence(self):
        response_json = {
            "document_type": "bank_payment",
            "confidence": 0.9,
            "fields": {"verification_code": "PAY-100"},
            "field_evidence": {"verification_code": "Verification code: PAY-100"},
            "line_items": [],
        }
        with patch.object(
            ollama_client,
            "chat",
            return_value=SimpleNamespace(
                message=SimpleNamespace(content=json.dumps(response_json))
            ),
        ):
            result = ollama_client.analyze_document_with_qwen("some OCR")
        self.assertEqual(result["fields"], response_json["fields"])

    def test_reports_fields_without_matching_evidence(self):
        response_json = {
            "document_type": "commercial_invoice",
            "confidence": 0.9,
            "fields": {"invoice_number": "INV-100"},
            "field_evidence": {},
            "line_items": [],
        }
        with patch.object(
            ollama_client,
            "chat",
            return_value=SimpleNamespace(
                message=SimpleNamespace(content=json.dumps(response_json))
            ),
        ):
            result = ollama_client.analyze_document_with_qwen("some OCR")
        self.assertEqual(result["evidence_status"]["fields_without_evidence"], ["invoice_number"])
        self.assertEqual(result["fields"], response_json["fields"])

    def test_normalizes_model_field_names_to_existing_document_keys(self):
        response_json = {
            "document_type": "warehouse_manifest",
            "confidence": 0.9,
            "fields": {"bl_net_weight": "20000", "gross_weight": "20010"},
            "field_evidence": {
                "bl_net_weight": "净重(KG): 20000",
                "gross_weight": "毛重(KG): 20010",
            },
            "line_items": [],
        }
        with patch.object(
            ollama_client,
            "chat",
            return_value=SimpleNamespace(
                message=SimpleNamespace(content=json.dumps(response_json))
            ),
        ):
            result = ollama_client.analyze_document_with_qwen("warehouse OCR")

        self.assertEqual(result["fields"], {
            "BL_NET_WEIGHT": "20000",
            "GROSS_WEIGHT": "20010",
        })
        self.assertEqual(set(result["fields"]), set(result["field_evidence"]))


if __name__ == "__main__":
    unittest.main()
