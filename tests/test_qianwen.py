import json
import shlex
import tempfile
import unittest
from io import BytesIO
from pathlib import Path
from unittest.mock import patch
from urllib.parse import parse_qs

from server import (
    DashboardHandler,
    build_http_request,
    load_snapshot,
    merge_qianwen_verification_curl,
    parse_curl,
    save_snapshot,
)


USAGE_URL = (
    "https://cs-data.qianwenai.com/data/api.json?product=sfm_bailian"
    "&action=BroadScopeAspnGateway"
    "&api=zeldaHttp.apikeyMgr.%2Ftokenplan%2Fpersonal%2Fapi%2Fv2%2Fusage"
)
SAVED_BODY = 'product=sfm_bailian&params=%7B%22Data%22%3A%7B%22scope%22%3A%22saved%22%7D%7D&sec_token=REDACTED_OLD&region=cn-beijing&blank='
NEW_BODY = 'params=%7B%22Data%22%3A%7B%22scope%22%3A%22different%22%7D%7D&sec_token=REDACTED_NEW%2B%2F%3D'


def usage_curl(cookie="login_qianwenai_ticket=REDACTED_NEW", body=NEW_BODY, url=USAGE_URL, content_type="application/x-www-form-urlencoded"):
    args = ["curl", "--url", url, "-H", "content-type: " + content_type, "-b", cookie]
    if body is not None:
        args.extend(["--data-raw", body])
    return shlex.join(args)


class QianwenVerificationTest(unittest.TestCase):
    def setUp(self):
        self.saved_curl = usage_curl("login_qianwenai_ticket=REDACTED_OLD", SAVED_BODY)

    def test_renews_cookie_and_sec_token_preserving_original_request_data(self):
        existing_url = USAGE_URL + "&saved=value"
        existing = usage_curl("login_qianwenai_ticket=REDACTED_OLD", SAVED_BODY, existing_url)
        existing += " -H 'content-length: 99999' -H 'host: cs-data.qianwenai.com' -H 'connection: keep-alive'"
        fresh = usage_curl() + " -H 'x-csrf-token: REDACTED_CSRF' -H 'content-length: 1'"
        merged = merge_qianwen_verification_curl(existing, fresh)
        url, args = parse_curl(merged)
        request, _ = build_http_request(args)
        self.assertEqual(url, existing_url)
        self.assertEqual(request.get_method(), "POST")
        self.assertEqual(request.get_header("Cookie"), "login_qianwenai_ticket=REDACTED_NEW")
        self.assertEqual(request.get_header("X-csrf-token"), "REDACTED_CSRF")
        self.assertEqual(request.data.decode(), SAVED_BODY.replace("sec_token=REDACTED_OLD", "sec_token=REDACTED_NEW%2B%2F%3D"))
        for name in ("Content-length", "Host", "Connection"):
            self.assertIsNone(request.get_header(name))
        self.assertNotIn("REDACTED_OLD", merged)

    def test_accepts_cookie_as_header_and_preserves_body_without_sec_token(self):
        saved = usage_curl(body="product=sfm_bailian&params=%7B%7D")
        fresh = shlex.join(["curl", USAGE_URL, "-H", "Cookie: login_qianwenai_ticket=REDACTED_HEADER"])
        request, _ = build_http_request(parse_curl(merge_qianwen_verification_curl(saved, fresh))[1])
        self.assertEqual(request.data, b"product=sfm_bailian&params=%7B%7D")
        self.assertEqual(request.get_header("Cookie"), "login_qianwenai_ticket=REDACTED_HEADER")

    def test_adds_new_sec_token_when_saved_form_did_not_include_it(self):
        saved = usage_curl(body="params=%7B%7D")
        request, _ = build_http_request(parse_curl(merge_qianwen_verification_curl(saved, usage_curl()))[1])
        self.assertEqual(parse_qs(request.data.decode())["sec_token"], ["REDACTED_NEW+/="])
        self.assertEqual(parse_qs(request.data.decode())["params"], ["{}"])

    def test_rejects_missing_cookie_or_missing_empty_or_duplicate_sec_token(self):
        for fresh in (
            usage_curl(cookie=""),
            shlex.join(["curl", USAGE_URL, "-H", "authorization: Bearer REDACTED"]),
            usage_curl(body=None),
            usage_curl(body="sec_token="),
            usage_curl(body="sec_token=REDACTED_ONE&sec_token=REDACTED_TWO"),
        ):
            with self.subTest(fresh=fresh), self.assertRaises(ValueError):
                merge_qianwen_verification_curl(self.saved_curl, fresh)

    def test_rejects_mismatched_endpoint_and_gateway_routing(self):
        for url in (
            USAGE_URL.replace("sfm_bailian", "different"),
            USAGE_URL.replace("BroadScopeAspnGateway", "different"),
            USAGE_URL.replace("%2Fusage", "%2Fother"),
            USAGE_URL + "&api=duplicate",
            USAGE_URL.replace("/data/api.json", "/other/data/api.json"),
            USAGE_URL.replace("qianwenai.com/", "qianwenai.com:8443/"),
            USAGE_URL.replace("https://", "http://"),
            "https://www.minimax.cn/backend/account/token_plan/remains_percent",
        ):
            with self.subTest(url=url), self.assertRaises(ValueError):
                merge_qianwen_verification_curl(self.saved_curl, usage_curl(url=url))

    def test_rejects_non_form_get_and_ambiguous_body_instead_of_losing_parameters(self):
        for fresh in (
            usage_curl(content_type="application/json"),
            usage_curl() + " -G",
            usage_curl() + " -X GET",
            usage_curl() + " --data 'sec_token=REDACTED_OTHER'",
        ):
            with self.subTest(fresh=fresh), self.assertRaises(ValueError):
                merge_qianwen_verification_curl(self.saved_curl, fresh)


class QianwenApiTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.paths = {name + "_path": Path(self.temp.name) / (name + ".json")
                      for name in ("requests", "results", "snapshot", "order", "hidden", "credentials")}
        self.accounts = {
            "acc_fixture_qw": {"source": "qianwen", "label": "Fixture", "curl": usage_curl("login_qianwenai_ticket=REDACTED_OLD", SAVED_BODY), "updatedAt": "2026-01-01"},
            "acc_fixture_other": {"source": "kimi", "curl": "REDACTED_OTHER", "kimiRefreshToken": "REDACTED_REFRESH"},
        }
        self.cache = {"acc_fixture_qw": {"ok": True, "status": 200, "body": '{"data":{"success":true,"DataV2":{"data":{"data":{"per1MonthPercentage":0.25}}}}}', "updatedAt": "2026-01-01"}}
        save_snapshot(self.paths["requests_path"], self.accounts)
        save_snapshot(self.paths["results_path"], self.cache)
        save_snapshot(self.paths["order_path"], list(self.accounts))
        save_snapshot(self.paths["hidden_path"], ["acc_fixture_other"])
        for name in ("snapshot", "credentials"):
            save_snapshot(self.paths[name + "_path"], {"fixture": name})
        self.before = {name: path.read_bytes() for name, path in self.paths.items()}

    def post(self, route, payload):
        handler = DashboardHandler.__new__(DashboardHandler)
        handler.path = route
        body = json.dumps(payload).encode()
        handler.headers = {"Content-Length": str(len(body))}
        handler.rfile = BytesIO(body)
        handler.send_json = lambda value: setattr(handler, "captured", value)
        handler.send_error = lambda code, message=None: setattr(handler, "error", (code, message))
        with patch.multiple(DashboardHandler, **self.paths):
            DashboardHandler.do_POST(handler)
        return handler

    def assert_unchanged(self, except_paths=()):
        for name, path in self.paths.items():
            if name not in except_paths:
                self.assertEqual(path.read_bytes(), self.before[name], name)

    def test_updates_existing_account_without_touching_cached_or_other_user_state(self):
        handler = self.post("/api/requests", {"id": "acc_fixture_qw", "qianwenVerificationCurl": usage_curl()})
        self.assertFalse(hasattr(handler, "error"))
        self.assertEqual(handler.captured["id"], "acc_fixture_qw")
        self.assertEqual(handler.captured["source"], "qianwen")
        self.assertNotIn("REDACTED", json.dumps(handler.captured))
        saved = load_snapshot(self.paths["requests_path"])
        self.assertEqual(list(saved), list(self.accounts))
        self.assertEqual(saved["acc_fixture_other"], self.accounts["acc_fixture_other"])
        self.assertEqual(saved["acc_fixture_qw"]["label"], "Fixture")
        request, _ = build_http_request(parse_curl(saved["acc_fixture_qw"]["curl"])[1])
        self.assertEqual(parse_qs(request.data.decode())["sec_token"], ["REDACTED_NEW+/="])
        self.assert_unchanged(except_paths=("requests_path",))

    def test_rejects_wrong_missing_or_unknown_account_and_incomplete_credentials_without_writes(self):
        for payload in (
            {"qianwenVerificationCurl": usage_curl()},
            {"id": "acc_fixture_unknown", "qianwenVerificationCurl": usage_curl()},
            {"id": "acc_fixture_other", "qianwenVerificationCurl": usage_curl()},
            {"id": "acc_fixture_qw", "qianwenVerificationCurl": ""},
            {"id": "acc_fixture_qw", "qianwenVerificationCurl": usage_curl(body=None)},
        ):
            with self.subTest(payload=payload):
                handler = self.post("/api/requests", payload)
                self.assertEqual(handler.error[0], 400)
                self.assert_unchanged()

    def test_targeted_login_failure_preserves_cache_and_does_not_refresh_other_accounts(self):
        body = '{"code":"200","data":{"success":false,"errorCode":"BailianGateway.Login.NotLogined","errorMsg":"BailianGateway.Login.NotLogined"}}'
        with patch("server.execute_curl", return_value=(200, body, "")) as execute, patch("server.refresh_kimi_access_token") as kimi:
            handler = self.post("/api/refresh", {"accountIds": ["acc_fixture_qw"]})
        self.assertEqual(execute.call_count, 1)
        kimi.assert_not_called()
        self.assertEqual(list(handler.captured), ["acc_fixture_qw"])
        self.assertFalse(handler.captured["acc_fixture_qw"]["ok"])
        self.assertEqual(handler.captured["acc_fixture_qw"]["error"], "BailianGateway.Login.NotLogined")
        self.assert_unchanged()

    def test_targeted_success_updates_only_selected_cache(self):
        body = self.cache["acc_fixture_qw"]["body"]
        with patch("server.execute_curl", return_value=(200, body, "")), patch("server.refresh_kimi_access_token") as kimi:
            handler = self.post("/api/refresh", {"accountIds": ["acc_fixture_qw"]})
        kimi.assert_not_called()
        self.assertTrue(handler.captured["acc_fixture_qw"]["ok"])
        self.assertEqual(load_snapshot(self.paths["results_path"])["acc_fixture_qw"]["body"], body)
        self.assert_unchanged(except_paths=("results_path",))

    def test_invalid_refresh_selection_is_rejected_before_provider_calls_or_writes(self):
        for ids in (None, [], "acc_fixture_qw", ["acc_fixture_unknown"], [False], ["acc_fixture_qw"] * 21):
            with self.subTest(ids=ids), patch("server.execute_curl") as execute:
                handler = self.post("/api/refresh", {"accountIds": ids})
                self.assertEqual(handler.error[0], 400)
                execute.assert_not_called()
                self.assert_unchanged()


if __name__ == "__main__":
    unittest.main()
