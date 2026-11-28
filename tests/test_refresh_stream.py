import json
import tempfile
import threading
import unittest
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest import mock
from urllib.request import Request, urlopen

from server import DashboardHandler


class RefreshStreamTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.accounts = {
            "acc_slow": {"source": "codexUsage", "curl": "slow"},
            "acc_fast": {"source": "codexUsage", "curl": "fast"},
            "acc_fail": {"source": "codexUsage", "curl": "fail"},
        }
        self.cached = {"acc_fail": {"ok": True, "status": 200, "body": "{}", "error": "", "updatedAt": "2026-01-01T00:00:00Z"}}
        (self.root / "requests.json").write_text(json.dumps(self.accounts))
        (self.root / "results.json").write_text(json.dumps(self.cached))

        class Handler(DashboardHandler):
            def log_message(self, *_):
                pass

        for name in ("requests", "results", "snapshot", "credentials", "order", "hidden"):
            setattr(Handler, name + "_path", self.root / (name + ".json"))
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self):
        self.httpd.shutdown()
        self.httpd.server_close()
        self.thread.join(timeout=5)
        self.tmp.cleanup()

    def post(self, payload):
        return Request(f"http://127.0.0.1:{self.httpd.server_port}/api/refresh",
                       data=json.dumps(payload).encode(), headers={"Content-Type": "application/json"})

    def test_streams_each_result_as_soon_as_it_finishes(self):
        fast_sent = threading.Event()

        def curl(command):
            if command == "slow":
                # The slow account only finishes after the fast line reached the client.
                self.assertTrue(fast_sent.wait(5))
                return 200, '{"slow":true}', ""
            if command == "fail":
                return 500, "", "upstream failed"
            return 200, '{"fast":true}', ""

        with mock.patch("server.execute_curl", side_effect=curl):
            with urlopen(self.post({"stream": True}), timeout=10) as response:
                self.assertTrue(response.headers["Content-Type"].startswith("application/x-ndjson"))
                lines = []
                for raw in response:
                    item = json.loads(raw)
                    lines.append(item)
                    if item["id"] == "acc_fast":
                        fast_sent.set()

        order = [item["id"] for item in lines]
        self.assertEqual(sorted(order), ["acc_fail", "acc_fast", "acc_slow"])
        self.assertLess(order.index("acc_fast"), order.index("acc_slow"))
        cached = json.loads((self.root / "results.json").read_text())
        self.assertEqual(json.loads(cached["acc_fast"]["body"]), {"fast": True})
        self.assertEqual(json.loads(cached["acc_slow"]["body"]), {"slow": True})
        # A failed refresh keeps the last successful cache.
        self.assertEqual(cached["acc_fail"], self.cached["acc_fail"])

    def test_queries_accounts_concurrently_without_stream(self):
        barrier = threading.Barrier(3, timeout=5)

        def curl(command):
            barrier.wait()
            return 200, json.dumps({"account": command}), ""

        with mock.patch("server.execute_curl", side_effect=curl):
            with urlopen(self.post({}), timeout=10) as response:
                results = json.load(response)
        self.assertEqual(sorted(results), ["acc_fail", "acc_fast", "acc_slow"])
        self.assertTrue(all(result["ok"] for result in results.values()))


if __name__ == "__main__":
    unittest.main()
