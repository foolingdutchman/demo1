import json
import os
import unittest
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.parse import parse_qs, urlsplit

from business_managers import outcall_api as api


class WaybillTrackingTests(unittest.TestCase):
    def setUp(self):
        browser = patch("playwright.sync_api.sync_playwright")
        self.addCleanup(browser.stop)
        self.playwright = browser.start()
        pw = self.playwright.return_value.__enter__.return_value
        self.page = pw.chromium.launch.return_value.__enter__.return_value.new_page.return_value

    def test_pil_matches_columns_and_preserves_different_events(self):
        table = self.page.locator.return_value.filter.return_value.first
        table.locator.return_value.evaluate_all.return_value = [
            ["Container #", "Size/Type", "Movement Type", "Date", "Latest Event", "Place"],
            ["FCIU9191865\nTrace", "40HC", "FCL/FCL", "10-Jul-2026 12:14:00",
             "I/B Empty Container Returned", "QINGDAO"],
            ["FFAU7291976\nTrace", "40HC", "FCL/FCL", "10-Jul-2026 10:00:00",
             "Discharged", "QINGDAO"],
        ]
        result = api.get_waybill_tracking("PIL", " pzu600012800 ")
        self.page.goto.assert_called_once_with(api.PIL_TRACKING_URL + "PZU600012800", wait_until="domcontentloaded")
        self.assertEqual(result["status"], "mixed")
        self.assertEqual(result["containers"][0]["container_number"], "FCIU9191865")
        self.assertEqual(result["containers"][1]["status"], "Discharged")

    @patch.dict(os.environ, CMA_CGM_API_KEY="test-only")
    @patch("business_managers.outcall_api.urlopen")
    def test_cma_cgm_reads_all_pages_and_uses_latest_actual_event(self, fetch):
        event = {
            "eventType": "EQUIPMENT", "eventClassifierCode": "ACT",
            "equipmentReference": "ECMU7402992", "eventDateTime": "2026-07-04T18:23:00+08:00",
            "equipmentEventTypeCode": "GTIN", "eventLocation": {"locationName": "QINGDAO"},
            "carrierSpecificData": {"internalEventLabel": "Gate in empty at depot"},
        }
        response = fetch.return_value.__enter__.return_value
        response.headers.get.side_effect = ["next+/=", None]
        response.read.side_effect = [
            json.dumps([event, dict(event, eventClassifierCode="EST", eventDateTime="2026-07-06T12:00:00Z")]),
            json.dumps([dict(event, eventDateTime="2026-07-04T11:00:00Z", carrierSpecificData={},
                             equipmentEventTypeCode="DISC"), dict(event, equipmentReference="TCLU6596702")]),
        ]
        result = api.get_waybill_tracking("达飞", "CMDUPSN0116984")
        self.playwright.assert_not_called()
        first, second = [call.args[0] for call in fetch.call_args_list]
        self.assertEqual(first.get_header("Keyid"), "test-only")
        self.assertNotIn("test-only", first.full_url)
        self.assertEqual(parse_qs(urlsplit(first.full_url).query)["transportDocumentReference"], ["PSN0116984"])
        self.assertEqual(parse_qs(urlsplit(second.full_url).query)["cursor"], ["next+/="])
        self.assertEqual(result["status"], "mixed")
        self.assertEqual([item["status"] for item in result["containers"]], ["DISC", "Gate in empty at depot"])
        self.assertEqual(result["containers"][1]["location"], "QINGDAO")

    @patch("business_managers.outcall_api.urlopen")
    def test_cma_requires_key_without_browser_fallback(self, fetch):
        with patch.dict(os.environ, CMA_CGM_API_KEY=""):
            with self.assertRaisesRegex(api.TrackingUnavailable, "CMA_CGM_API_KEY"):
                api.get_waybill_tracking("CMA CGM", "PSN0116984")
        fetch.assert_not_called()
        self.playwright.assert_not_called()

    @patch.dict(os.environ, CMA_CGM_API_KEY="test-only")
    @patch("business_managers.outcall_api.urlopen")
    def test_cma_empty_estimated_and_unauthorized_are_not_shipment_statuses(self, fetch):
        response = fetch.return_value.__enter__.return_value
        response.headers = {}
        response.read.side_effect = [b"[]", b'[{"eventType":"EQUIPMENT","eventClassifierCode":"PLN"}]']
        with self.assertRaises(api.WaybillNotFound):
            api.get_waybill_tracking("CMA_CGM", "PSN0116984")
        with self.assertRaisesRegex(api.TrackingUnavailable, "no actual"):
            api.get_waybill_tracking("CMA_CGM", "PSN0116984")
        fetch.side_effect = HTTPError(api.CMA_CGM_EVENTS_URL, 403, "Forbidden", {}, None)
        with self.assertRaisesRegex(api.TrackingUnavailable, "subscription"):
            api.get_waybill_tracking("CMA_CGM", "PSN0116984")

    def test_maersk_distinguishes_absent_and_unparseable_results(self):
        main = self.page.locator.return_value
        main.aria_snapshot.return_value = "- main: No results found"
        with self.assertRaises(api.WaybillNotFound):
            api.get_waybill_tracking("Maersk", "235092854")
        main.aria_snapshot.return_value = "- main"
        self.page.title.return_value = "235092854 | Shipment, Parcel & Container Tracking | Maersk"
        main.inner_text.return_value = "MRKU7330625\nEstimated arrival\n10 July"
        with self.assertRaises(api.TrackingUnavailable):
            api.get_waybill_tracking("Maersk", "235092854")
        main.inner_text.return_value = "MRKU7330625\nLatest event\nDischarged"
        result = api.get_waybill_tracking("马士基", "MAEU235092854")
        self.assertEqual(result["status"], "Discharged")
        self.assertEqual(result["BL_NUMBER"], "235092854")

    def test_invalid_queries_never_open_a_browser(self):
        for carrier, number in [("unknown", "123456789"), ("PIL", "PZU1&refNo=2"),
                                ("MAERSK", "1234"), ("CMA_CGM", "CMDU1")]:
            with self.assertRaises(ValueError):
                api.get_waybill_tracking(carrier, number)
        self.playwright.assert_not_called()
