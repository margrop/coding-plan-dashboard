import hashlib
import json
import tempfile
import unittest
from io import BytesIO
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError, URLError

from server import (
    CLAUDE_USAGE_URL, DashboardHandler, _NoManagementRedirect, _cliproxy_management,
    execute_claude_usage, list_claude_oauth_accounts, load_snapshot,
    provider_response_ok, save_snapshot,
)


AUTH_FILE = {"id": "claude-fixture.json", "name": "claude-fixture.json", "provider": "claude",
             "account_type": "oauth", "auth_index": "fixture-current-index", "label": "Fixture Claude",
             "email": "fixture@example.com", "disabled": False}
REFERENCE = hashlib.sha256(b"claude\0claude-fixture.json").hexdigest()
QUOTA = {"five_hour": {"utilization": 2, "resets_at": "2026-10-17T12:00:00Z"},
         "seven_day": {"utilization": 0, "resets_at": None}, "seven_day_opus": None}
CATALOG = {REFERENCE: {"authIndex": "fixture-current-index", "label": "Fixture Claude", "disabled": False}}


class ClaudeTransportTest(unittest.TestCase):
    def test_requires_server_configuration_and_restricts_base_to_an_origin(self):
        with patch.dict("os.environ", {"CLIPROXYAPI_BASE_URL": "", "CLIPROXYAPI_MANAGEMENT_KEY": ""}):
            with self.assertRaisesRegex(ValueError, "requires CLIPROXYAPI"):
                _cliproxy_management("auth-files")
        for base in ("file:///tmp/test", "http://user:REDACTED@example.com", "https://example.com/path", "https://example.com?key=REDACTED"):
            with self.subTest(base=base), patch.dict("os.environ", {"CLIPROXYAPI_BASE_URL": base, "CLIPROXYAPI_MANAGEMENT_KEY": "REDACTED_MANAGEMENT"}), self.assertRaises(ValueError):
                _cliproxy_management("auth-files")

    def test_management_uses_server_key_and_no_redirect_or_proxy_environment(self):
        class Response:
            status = 200
            def __enter__(self): return self
            def __exit__(self, *args): pass
            def read(self, size): return b'{"files":[]}'

        with patch.dict("os.environ", {"CLIPROXYAPI_BASE_URL": "http://cliproxy.example.lan:8317/", "CLIPROXYAPI_MANAGEMENT_KEY": "REDACTED_MANAGEMENT"}), patch("server.build_opener") as build:
            build.return_value.open.return_value = Response()
            self.assertEqual(_cliproxy_management("auth-files"), {"files": []})
            request = build.return_value.open.call_args.args[0]
            self.assertEqual(request.full_url, "http://cliproxy.example.lan:8317/v0/management/auth-files")
            self.assertEqual(request.get_header("Authorization"), "Bearer REDACTED_MANAGEMENT")
            self.assertEqual(build.call_args.args[0].proxies, {})
            self.assertIsInstance(build.call_args.args[1], _NoManagementRedirect)
            self.assertIsNone(build.call_args.args[1].redirect_request(None, None, 302, "", {}, "http://other.example"))

    def test_management_errors_do_not_leak_provider_bodies_or_credentials(self):
        errors = [HTTPError("http://example.com", 401, "REDACTED_SECRET", {}, BytesIO(b'REDACTED_SECRET')),
                  URLError("REDACTED_SECRET"), TimeoutError("REDACTED_SECRET")]
        for error in errors:
            with self.subTest(error=type(error).__name__), patch.dict("os.environ", {"CLIPROXYAPI_BASE_URL": "https://cliproxy.example.com", "CLIPROXYAPI_MANAGEMENT_KEY": "REDACTED_MANAGEMENT"}), patch("server.build_opener") as build:
                build.return_value.open.side_effect = error
                with self.assertRaises(ValueError) as raised:
                    _cliproxy_management("auth-files")
                self.assertNotIn("REDACTED_SECRET", str(raised.exception))

    def test_discovers_only_claude_oauth_and_uses_stable_identity_not_transient_index(self):
        files = [AUTH_FILE, dict(AUTH_FILE, provider="codex"), dict(AUTH_FILE, account_type="api_key"), None]
        with patch("server._cliproxy_management", return_value={"files": files}):
            self.assertEqual(list_claude_oauth_accounts(), CATALOG)
        with patch("server._cliproxy_management", return_value={"files": [dict(AUTH_FILE, auth_index="fixture-rotated-index")]}):
            updated = list_claude_oauth_accounts()
        self.assertEqual(list(updated), [REFERENCE])
        self.assertEqual(updated[REFERENCE]["authIndex"], "fixture-rotated-index")

    def test_queries_fixed_usage_endpoint_with_token_placeholder_and_filters_cached_body(self):
        payload = dict(QUOTA, spend={"private": "REDACTED_SECRET"})
        with patch("server._cliproxy_management", return_value={"status_code": 200, "header": {"set-cookie": "REDACTED_SECRET"}, "body": json.dumps(payload)}) as management:
            status, body, error = execute_claude_usage({"claudeAccountId": REFERENCE}, CATALOG)
        self.assertEqual(status, 200)
        self.assertEqual(error, "")
        self.assertNotIn("REDACTED_SECRET", body)
        call = management.call_args.args[1]
        self.assertEqual(call["authIndex"], "fixture-current-index")
        self.assertEqual(call["url"], CLAUDE_USAGE_URL)
        self.assertEqual(call["method"], "GET")
        self.assertEqual(call["header"]["Authorization"], "Bearer $TOKEN$")
        self.assertTrue(provider_response_ok("claude", status, body))

    def test_nested_http_failure_and_malformed_quota_are_failures_with_sanitized_errors(self):
        responses = [
            {"status_code": 401, "body": "REDACTED_SECRET"},
            {"status_code": 429, "body": "REDACTED_SECRET"},
            {"status_code": 200, "body": '{"type":"error","error":{"message":"REDACTED_SECRET"}}'},
            {"status_code": 200, "body": "not JSON REDACTED_SECRET"},
            {"status_code": 200, "body": '{"five_hour":{"utilization":null}}'},
            {"status_code": 200, "body": '{"five_hour":{"utilization":false}}'},
            {"status_code": False, "body": "REDACTED_SECRET"},
        ]
        for response in responses:
            with self.subTest(response=response), patch("server._cliproxy_management", return_value=response):
                status, body, error = execute_claude_usage({"claudeAccountId": REFERENCE}, CATALOG)
            self.assertNotEqual(status, 200)
            self.assertEqual(body, "")
            self.assertNotIn("REDACTED_SECRET", error)

    def test_disabled_or_removed_account_does_not_call_upstream(self):
        for catalog in ({}, {REFERENCE: dict(CATALOG[REFERENCE], disabled=True)}):
            with patch("server._cliproxy_management") as management:
                status, _, _ = execute_claude_usage({"claudeAccountId": REFERENCE}, catalog)
            self.assertIn(status, (403, 404))
            management.assert_not_called()

    def test_hundred_percent_quota_is_success_and_empty_data_is_not(self):
        self.assertTrue(provider_response_ok("claude", 200, '{"five_hour":{"utilization":100}}'))
        for body in ('{}', '[]', 'null', '{"five_hour":{"utilization":null}}', '{"error":"unauthorized"}'):
            self.assertFalse(provider_response_ok("claude", 200, body))


class ClaudeApiTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.paths = {name + "_path": Path(temp.name) / (name + ".json")
                      for name in ("requests", "results", "snapshot", "order", "hidden", "credentials")}
        self.existing = {"acc_fixture_other": {"source": "kimi", "label": "Keep", "curl": "REDACTED_OTHER"}}
        for name, path in self.paths.items():
            value = self.existing if name == "requests_path" else {"fixture": name}
            save_snapshot(path, value)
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

    def assert_untouched(self, except_names=()):
        for name, path in self.paths.items():
            if name not in except_names:
                self.assertEqual(path.read_bytes(), self.before[name], name)

    def test_sync_is_additive_idempotent_and_preserves_existing_labels_and_user_state(self):
        with patch("server.list_claude_oauth_accounts", return_value=CATALOG):
            first = self.post("/api/claude/accounts", {})
        self.assertEqual(first.captured["added"], 1)
        account_id = first.captured["accountIds"][0]
        accounts = load_snapshot(self.paths["requests_path"])
        self.assertEqual(accounts["acc_fixture_other"], self.existing["acc_fixture_other"])
        self.assertEqual(list(accounts), ["acc_fixture_other", account_id])
        self.assertEqual(accounts[account_id]["claudeAccountId"], REFERENCE)
        self.assertNotIn("authIndex", accounts[account_id])
        self.assert_untouched(("requests_path",))
        self.post("/api/requests", {"id": account_id, "label": "Custom label", "curl": ""})
        updated = self.paths["requests_path"].read_bytes()
        with patch("server.list_claude_oauth_accounts", return_value=CATALOG):
            second = self.post("/api/claude/accounts", {})
        self.assertEqual(second.captured["added"], 0)
        self.assertEqual(second.captured["accountIds"], [account_id])
        self.assertEqual(self.paths["requests_path"].read_bytes(), updated)
        self.assertEqual(load_snapshot(self.paths["requests_path"])[account_id]["claudeAccountId"], REFERENCE)

    def test_sync_skips_disabled_accounts_and_failure_does_not_write(self):
        with patch("server.list_claude_oauth_accounts", return_value={REFERENCE: dict(CATALOG[REFERENCE], disabled=True)}):
            result = self.post("/api/claude/accounts", {})
        self.assertEqual(result.captured["accountIds"], [])
        self.assert_untouched()
        with patch("server.list_claude_oauth_accounts", side_effect=ValueError("CLIProxyAPI is unavailable")):
            result = self.post("/api/claude/accounts", {})
        self.assertEqual(result.error[0], 400)
        self.assert_untouched()

    def test_refresh_failure_preserves_success_cache_and_other_accounts(self):
        accounts = dict(self.existing, acc_fixture_claude={"source": "claude", "claudeAccountId": REFERENCE, "curl": ""})
        save_snapshot(self.paths["requests_path"], accounts)
        cache = {"acc_fixture_claude": {"ok": True, "body": json.dumps(QUOTA), "status": 200, "updatedAt": "2026-01-01"}}
        save_snapshot(self.paths["results_path"], cache)
        saved = {name: path.read_bytes() for name, path in self.paths.items()}
        with patch("server.list_claude_oauth_accounts", return_value=CATALOG), patch("server._cliproxy_management", return_value={"status_code": 401, "body": "REDACTED_SECRET"}), patch("server.execute_curl") as curl:
            result = self.post("/api/refresh", {"accountIds": ["acc_fixture_claude"]})
        curl.assert_not_called()
        self.assertFalse(result.captured["acc_fixture_claude"]["ok"])
        self.assertEqual(result.captured["acc_fixture_claude"]["status"], 401)
        self.assertNotIn("REDACTED_SECRET", json.dumps(result.captured))
        for name, path in self.paths.items():
            self.assertEqual(path.read_bytes(), saved[name], name)

    def test_multiple_claude_accounts_resolve_catalog_once_and_retain_other_cache(self):
        accounts = dict(self.existing, acc_fixture_a={"source": "claude", "claudeAccountId": REFERENCE}, acc_fixture_b={"source": "claude", "claudeAccountId": REFERENCE})
        save_snapshot(self.paths["requests_path"], accounts)
        with patch("server.list_claude_oauth_accounts", return_value=CATALOG) as catalog, patch("server._cliproxy_management", return_value={"status_code": 200, "body": json.dumps(QUOTA)}), patch("server.execute_curl") as curl:
            result = self.post("/api/refresh", {"accountIds": ["acc_fixture_a", "acc_fixture_b"]})
        catalog.assert_called_once()
        curl.assert_not_called()
        self.assertTrue(all(v["ok"] for v in result.captured.values()))
        self.assertEqual(load_snapshot(self.paths["results_path"])["fixture"], "results_path")


if __name__ == "__main__":
    unittest.main()
