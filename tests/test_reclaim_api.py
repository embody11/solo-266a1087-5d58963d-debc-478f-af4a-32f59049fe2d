"""Flask API tests for the post-close reclamation endpoints."""

import json
import os
import sys
import tempfile
import time
import unittest

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, REPO)

# Isolate DATA_DIR before importing the app (app reads it at import time).
_API_TMP = tempfile.mkdtemp(prefix="reclaim-api-")
os.environ["DATA_DIR"] = _API_TMP

import app as flask_app  # noqa: E402


class ReclaimApiBase(unittest.TestCase):
    def setUp(self):
        # Fresh in-process drill + reclaim singleton for every test.
        flask_app._drill = None
        flask_app._generation = 0
        flask_app._reclaim = None
        self.client = flask_app.app.test_client()

    def call(self, path, payload=None, method=None):
        if method is None:
            method = "POST" if payload is not None else "GET"
        if payload is None:
            return self.client.open(path, method=method)
        return self.client.open(
            path, method=method,
            data=json.dumps(payload), content_type="application/json",
        )

    def wait_state(self, want, timeout=10):
        end = time.time() + timeout
        while time.time() < end:
            snap = self.call("/api/state").get_json()
            if snap["state"] == want:
                return snap
            time.sleep(0.05)
        raise AssertionError(f"state did not reach {want}")

    def wait_reclaim(self, terminal=("succeeded", "failed"), timeout=15):
        end = time.time() + timeout
        last = None
        while time.time() < end:
            body = self.call("/api/reclaim/status").get_json()
            last = body
            op = body.get("op") or {}
            if op.get("status") in terminal:
                return body
            time.sleep(0.05)
        raise AssertionError(f"reclaim did not finish: {last}")

    def run_closed_drill_with_readings(self, per_path=12):
        self.assertEqual(self.call("/api/reset", {}).status_code, 200)
        self.assertEqual(self.call("/api/configure", {
            "countdown_s": 30, "close_reserve_s": 2,
            "delays": {"collector_a": 0, "collector_b": 0},
        }).status_code, 200)
        self.assertEqual(self.call("/api/alarm", {}).status_code, 200)
        pushed = []
        for i in range(per_path):
            for name, base in (("collector_a", 20.0), ("collector_b", 40.0)):
                res = self.call(f"/api/push/{name}", {"value": round(base + i, 2)})
                self.assertEqual(res.status_code, 200, res.get_data(as_text=True))
                pushed.append(res.get_json()["reading"]["id"])
        # Wait for every manual push to land.
        end = time.time() + 10
        while time.time() < end:
            rows = self.call("/api/readings").get_json()["committed"]
            if len(rows) >= per_path * 2:
                break
            time.sleep(0.05)
        self.call("/api/stop/collector_a", {})
        self.call("/api/stop/collector_b", {})
        end = time.time() + 10
        while time.time() < end:
            snap = self.call("/api/state").get_json()
            if snap["both_stopped"]:
                break
            time.sleep(0.05)
        close = self.call("/api/close", {})
        self.assertEqual(close.get_json()["state"], "closed", close.get_data(as_text=True))
        return pushed


class TestReclaimApi(ReclaimApiBase):
    def test_run_rejected_before_close(self):
        self.call("/api/reset", {})
        res = self.call("/api/reclaim/run", {"keep_a": 1, "keep_b": 1})
        self.assertEqual(res.status_code, 409)
        self.assertEqual(res.get_json()["code"], "not_closed")
        # Status reports the panel as disabled.
        body = self.call("/api/reclaim/status").get_json()
        self.assertFalse(body["enabled"])
        self.assertEqual(body["status"], "idle")

    def test_preview_run_success_ledger_and_details(self):
        # Enough rows that trimming genuinely returns SQLite pages (file size
        # drops across page-count boundaries).
        pushed = self.run_closed_drill_with_readings(per_path=45)
        pre_rows = self.call("/api/readings").get_json()["committed"]
        pre_ids = [r["reading_id"] for r in pre_rows]
        self.assertGreaterEqual(len(pre_ids), 90)

        preview = self.call("/api/reclaim/preview",
                            {"keep_a": 3, "keep_b": 2}).get_json()
        self.assertEqual(preview["collectors"]["collector_a"]["keep"], 3)
        self.assertEqual(preview["collectors"]["collector_b"]["keep"], 2)
        expected_keep = set(
            preview["collectors"]["collector_a"]["keep_ids"]
            + preview["collectors"]["collector_b"]["keep_ids"]
        )

        res = self.call("/api/reclaim/run", {
            "keep_a": 3, "keep_b": 2, "temp_limit_bytes": 64 * 1024 * 1024,
        })
        self.assertEqual(res.status_code, 200, res.get_data(as_text=True))
        body = self.wait_reclaim()
        self.assertTrue(body["enabled"])
        op = body["op"]
        self.assertEqual(op["status"], "succeeded", op.get("error"))
        self.assertEqual(op["rows_after"], 5)
        self.assertLess(op["after_bytes"], op["before_bytes"])
        self.assertGreater(op["freed_bytes"], 0)

        rows = self.call("/api/readings").get_json()["committed"]
        self.assertEqual(len(rows), 5)
        self.assertEqual({r["reading_id"] for r in rows}, expected_keep)

        # The ledger still records every id of the round with markers.
        ledger = op["ledger"]
        self.assertEqual({e["id"] for e in ledger}, set(pre_ids))
        kept = {e["id"] for e in ledger if e["kept"]}
        self.assertEqual(kept, expected_keep)
        deleted_ids = {e["id"] for e in ledger if not e["kept"]}
        # Deleted ids remain in the drill's round committed lists.
        snap = self.call("/api/state").get_json()
        card_committed = set()
        for c in snap["collectors"]:
            card_committed.update(c["committed"])
        self.assertTrue(deleted_ids <= card_committed)
        self.assertTrue(set(pushed) <= card_committed)

    def test_tiny_temp_limit_fails_cleans_and_retry_succeeds(self):
        self.run_closed_drill_with_readings(per_path=10)
        before_rows = self.call("/api/readings").get_json()["committed"]
        self.assertGreaterEqual(len(before_rows), 20)

        res = self.call("/api/reclaim/run", {
            "keep_a": 4, "keep_b": 4, "temp_limit_bytes": 1,
        })
        self.assertEqual(res.status_code, 200)
        body = self.wait_reclaim()
        op = body["op"]
        self.assertEqual(op["status"], "failed")
        self.assertEqual(op["error_code"], "temp_limit")

        # The original library (pre-attempt state) remains fully queryable.
        rows = self.call("/api/readings").get_json()["committed"]
        self.assertEqual(len(rows), len(before_rows))

        # Retry with an MB cap via the form-style field.
        res = self.call("/api/reclaim/run", {
            "keep_a": 4, "keep_b": 4, "temp_limit_mb": 64,
        })
        self.assertEqual(res.status_code, 200)
        body = self.wait_reclaim()
        self.assertEqual(body["op"]["status"], "succeeded", body["op"].get("error"))
        self.assertEqual(body["op"]["rows_after"], 8)
        rows = self.call("/api/readings").get_json()["committed"]
        self.assertEqual(len(rows), 8)

    def test_invalid_keep_rejected(self):
        self.run_closed_drill_with_readings(per_path=4)
        res = self.call("/api/reclaim/run", {"keep_a": -2, "keep_b": 1})
        self.assertEqual(res.status_code, 400)
        res = self.call("/api/reclaim/run", {"keep_a": "x", "keep_b": 1})
        self.assertEqual(res.status_code, 400)

    def test_alternative_key_shapes(self):
        self.run_closed_drill_with_readings(per_path=6)
        # Short-letter keys inside a keep block.
        prev = self.call("/api/reclaim/preview", {"keep": {"a": 2, "b": 1}}).get_json()
        self.assertEqual(prev["collectors"]["collector_a"]["keep"], 2)
        self.assertEqual(prev["collectors"]["collector_b"]["keep"], 1)
        # Generic temp_limit alias is interpreted as bytes -> tiny cap fails.
        self.call("/api/reclaim/run", {"keep": {"a": 1, "b": 1}, "temp_limit": 1})
        body = self.wait_reclaim()
        self.assertEqual(body["op"]["status"], "failed")
        self.assertEqual(body["op"]["error_code"], "temp_limit")
        # Documented flat keys without a cap retry succeeds.
        self.call("/api/reclaim/run", {"keep_a": 1, "keep_b": 1})
        body = self.wait_reclaim()
        self.assertEqual(body["op"]["status"], "succeeded", body["op"].get("error"))
        self.assertEqual(body["op"]["rows_after"], 2)


if __name__ == "__main__":
    unittest.main(verbosity=2)
