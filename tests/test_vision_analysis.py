import json
import unittest
from unittest.mock import patch

from docs_analysis import vision_analysis


def page_with_crop():
    return [{
        "review_crops": [{
            "type": "table",
            "text": "NET WEIGHT KGS GROSS WEIGHT",
            "mime_type": "image/jpeg",
            "image_base64": "ZmFrZQ==",
        }],
    }]


class VisionAnalysisTests(unittest.TestCase):
    def test_disabled_review_does_not_call_provider(self):
        with patch.dict(vision_analysis.os.environ, {"AI_VISION_REVIEW_ENABLED": "false"}), \
             patch("docs_analysis.ai_analysis.request_ai_completion") as request:
            result = vision_analysis.review_missing_fields({
                "category": "bill_of_lading", "fields": {},
            }, page_with_crop())
        request.assert_not_called()
        self.assertNotIn("vision_review", result)

    def test_only_valid_high_confidence_missing_fields_are_suggestions(self):
        response = json.dumps({
            "fields": {
                "BL_NUMBER": {
                    "value": "psn0116980", "confidence": .95,
                    "evidence": "Bill number cell", "bbox": [1, 2, 3, 4],
                },
                "BL_NET_WEIGHT": {
                    "value": "100,000 KGS", "confidence": .91,
                    "evidence": "Net weight row", "bbox": [1, 2, 3, 4],
                    "crop_index": 0,
                },
                "GROSS_WEIGHT": {
                    "value": "not a weight", "confidence": .99,
                    "evidence": "unclear",
                    "crop_index": 0,
                },
            },
        })
        with patch.dict(vision_analysis.os.environ, {
            "AI_VISION_REVIEW_ENABLED": "true",
            "AI_VISION_REVIEW_MIN_CONFIDENCE": "0.9",
        }), patch("docs_analysis.ai_analysis.AI_API_KEY", "test-key"), \
             patch("docs_analysis.ai_analysis.AI_MODEL", "MiniMax-M3.1-Flash"), \
             patch("docs_analysis.ai_analysis.request_ai_completion",
                   return_value=response) as request:
            result = vision_analysis.review_missing_fields({
                "category": "bill_of_lading",
                "fields": {"BL_NUMBER": "LOCAL-1"},
            }, page_with_crop())
        message_content = request.call_args.args[0][1]["content"]
        self.assertEqual(message_content[1]["type"], "text")
        self.assertEqual(message_content[2]["type"], "image_url")
        self.assertEqual(result["vision_review"]["status"], "needs_review")
        self.assertIn("BL_NET_WEIGHT", result["vision_review"]["accepted_fields"])
        self.assertNotIn("BL_NUMBER", result["vision_review"]["accepted_fields"])
        self.assertEqual(result["fields"], {"BL_NUMBER": "LOCAL-1"})
        self.assertEqual(result["suggested_fields"]["BL_NET_WEIGHT"], "100,000 KGS")

    def test_valid_vision_result_never_auto_applies_business_fields(self):
        response = json.dumps({
            "fields": {
                "BL_NET_WEIGHT": {
                    "value": "100000", "confidence": .99,
                    "evidence": "visible net weight",
                    "crop_index": 0,
                },
                "WEIGHT_UNIT": {
                    "value": "kgs", "confidence": .98,
                    "evidence": "visible unit",
                    "crop_index": 0,
                },
            },
        })
        with patch.dict(vision_analysis.os.environ, {
            "AI_VISION_REVIEW_ENABLED": "true",
            "AI_VISION_REVIEW_AUTO_APPLY": "true",
        }), patch("docs_analysis.ai_analysis.AI_API_KEY", "test-key"), \
             patch("docs_analysis.ai_analysis.AI_MODEL", "MiniMax-M3.1-Flash"), \
             patch("docs_analysis.ai_analysis.request_ai_completion",
                   return_value=response):
            result = vision_analysis.review_missing_fields({
                "category": "bill_of_lading",
                "fields": {"BL_NUMBER": "BL-1"},
                "waybill": {"BL_NET_WEIGHT": "", "WEIGHT_UNIT": ""},
            }, page_with_crop())
        self.assertEqual(result["vision_review"]["status"], "needs_review")
        self.assertNotIn("BL_NET_WEIGHT", result["fields"])
        self.assertNotIn("WEIGHT_UNIT", result["fields"])
        self.assertEqual(result["waybill"]["BL_NET_WEIGHT"], "")
        self.assertEqual(result["waybill"]["WEIGHT_UNIT"], "")

    def test_malformed_provider_response_keeps_local_analysis(self):
        original = {"category": "bill_of_lading", "fields": {"BL_NUMBER": "BL-1"}}
        with patch.dict(vision_analysis.os.environ, {
            "AI_VISION_REVIEW_ENABLED": "true",
        }), patch("docs_analysis.ai_analysis.AI_API_KEY", "test-key"), \
             patch("docs_analysis.ai_analysis.AI_MODEL", "MiniMax-M3.1-Flash"), \
             patch("docs_analysis.ai_analysis.request_ai_completion",
                   return_value="not-json"):
            result = vision_analysis.review_missing_fields(original, page_with_crop())
        self.assertEqual(result["fields"], original["fields"])
        self.assertEqual(result["vision_review"]["status"], "failed")

    def test_provider_failure_retries_once_before_returning_failure(self):
        from docs_analysis import ai_analysis

        with patch.dict(vision_analysis.os.environ, {
            "AI_VISION_REVIEW_ENABLED": "true",
        }), patch("docs_analysis.ai_analysis.AI_API_KEY", "test-key"), \
             patch("docs_analysis.ai_analysis.AI_MODEL", "MiniMax-M3.1-Flash"), \
             patch("docs_analysis.ai_analysis.request_ai_completion", side_effect=[
                 ai_analysis.AIProviderError(502, "ai.provider_failed"),
                 json.dumps({"fields": {}}),
             ]) as request, patch("docs_analysis.vision_analysis.time.sleep") as sleep:
            result = vision_analysis.review_missing_fields({
                "category": "bill_of_lading", "fields": {"BL_NUMBER": "BL-1"},
            }, page_with_crop())
        self.assertEqual(request.call_count, 2)
        sleep.assert_called_once_with(1)
        self.assertEqual(result["vision_review"]["status"], "no_valid_result")

    def test_conflicting_weight_units_are_rejected_together(self):
        response = json.dumps({
            "fields": {
                "BL_NET_WEIGHT": {
                    "value": "100000 KG", "confidence": .99, "crop_index": 0,
                },
                "WEIGHT_UNIT": {
                    "value": "MT", "confidence": .99, "crop_index": 0,
                },
            },
        })
        with patch.dict(vision_analysis.os.environ, {
            "AI_VISION_REVIEW_ENABLED": "true",
        }), patch("docs_analysis.ai_analysis.AI_API_KEY", "test-key"), \
             patch("docs_analysis.ai_analysis.AI_MODEL", "MiniMax-M3.1-Flash"), \
             patch("docs_analysis.ai_analysis.request_ai_completion",
                   return_value=response):
            result = vision_analysis.review_missing_fields({
                "category": "bill_of_lading", "fields": {"BL_NUMBER": "BL-1"},
            }, page_with_crop())
        self.assertEqual(result["vision_review"]["accepted_fields"], {})
        self.assertTrue({"BL_NET_WEIGHT", "WEIGHT_UNIT"} <= set(
            result["vision_review"]["rejected_fields"]
        ))


if __name__ == "__main__":
    unittest.main()
