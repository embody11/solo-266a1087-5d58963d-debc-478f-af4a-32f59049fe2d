"""Unit tests for the post-close SQLite library reclamation manager."""

import os
import sqlite3
import sys
import tempfile
import time
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import drill  # noqa: E402
import reclaim  # noqa: E402


class ReclaimBase(unittest.TestCase):
    delay_ms = 0

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="reclaim-test-")
        self.db = os.path.join(self.tmp.name, "readings.db")
        self.worker = drill.IngestWorker(self.db)
        self.worker.set_delays({"collector_a": 0, "collector_b": 0})
        self.a = drill.Collector("collector_a", delay_ms=self.delay_ms)
        self.b = drill.Collector("collector_b", delay_ms=self.delay_ms)
        self.a.bind(self.worker)
        self.b.bind(self.worker)
        self.a.state = drill.COLLECTING
        self.b.state = drill.COLLECTING
        self.mgr = reclaim.ReclaimManager(lambda: self.db)

    def tearDown(self):
        try:
            self.worker.close()
        except Exception:
            pass
        self.tmp.cleanup()

    def push_path(self, collector, n, base=20.0):
        ids = []
        for i in range(n):
            rec = collector.push_reading(round(base + i * 0.25, 2))
            ids.append(rec["id"])
        self.worker.flush(timeout=10)
        return ids

    def close_library(self):
        # Mirrors the drill's 确认关库 path: writer drained, connection closed.
        self.worker.close()

    def ordered_rows(self):
        conn = sqlite3.connect(self.db)
        conn.row_factory = sqlite3.Row
        try:
            return [dict(r) for r in conn.execute(
                "SELECT reading_id, collector, value, committed_at "
                "FROM readings ORDER BY committed_at ASC, rowid ASC"
            ).fetchall()]
        finally:
            conn.close()

    def run_reclaim(self, keep_a, keep_b, limit=None):
        self.mgr.start(
            {"collector_a": keep_a, "collector_b": keep_b},
            limit,
        )
        return self.mgr.wait_done(timeout=20)

    def temp_files(self):
        return [
            name for name in os.listdir(self.tmp.name)
            if ".reclaim-" in name
        ]


class TestReclaimSelection(ReclaimBase):
    def test_keeps_last_n_per_path_by_commit_order(self):
        ids_a = self.push_path(self.a, 60)
        ids_b = self.push_path(self.b, 50)
        self.close_library()
        rows = self.ordered_rows()
        self.assertEqual(len(rows), 110)

        expected_a = ids_a[-4:]
        expected_b = ids_b[-3:]
        expected_kept = set(expected_a) | set(expected_b)

        plan = self.mgr.preview({"collector_a": 4, "collector_b": 3})
        self.assertEqual(plan["collectors"]["collector_a"]["keep_ids"], expected_a)
        self.assertEqual(plan["collectors"]["collector_b"]["keep_ids"], expected_b)
        self.assertEqual(plan["collectors"]["collector_a"]["delete"], 56)
        self.assertEqual(plan["collectors"]["collector_b"]["delete"], 47)

        op = self.run_reclaim(4, 3, limit=64 * 1024 * 1024)
        self.assertEqual(op.status, reclaim.SUCCEEDED, op.error)
        self.assertEqual(op.rows_after, 7)
        self.assertEqual(op.keep_effective, {"collector_a": 4, "collector_b": 3})
        self.assertEqual(op.deleted_counts, {"collector_a": 56, "collector_b": 47})

        remaining = self.ordered_rows()
        self.assertEqual(len(remaining), 7)
        self.assertEqual({r["reading_id"] for r in remaining}, expected_kept)
        # Rebuilt file preserves global commit order.
        self.assertEqual(
            [r["reading_id"] for r in remaining],
            [r["reading_id"] for r in rows if r["reading_id"] in expected_kept],
        )

        # The round ledger records every id with keep/delete markers.
        ledger = op.to_dict()["ledger"]
        self.assertEqual(len(ledger), 110)
        flags = {e["id"]: e["kept"] for e in ledger}
        for rid in ids_a + ids_b:
            self.assertIn(rid, flags)
        for rid in expected_kept:
            self.assertTrue(flags[rid], f"{rid} should be kept")
        for rid in ids_a[:-4] + ids_b[:-3]:
            self.assertFalse(flags[rid], f"{rid} should be marked deleted")

        # The rebuilt database contains only the readings table (plus its
        # auto-index); the round ledger lives in the manager/API record and
        # the drill's in-memory committed lists, not in extra DB rows.
        conn = sqlite3.connect(self.db)
        try:
            tables = [
                r[0] for r in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table' ORDER BY name"
                ).fetchall()
            ]
        finally:
            conn.close()
        self.assertEqual(tables, ["readings"])

        # File bytes actually shrink and no temp files remain.
        self.assertIsNotNone(op.before_bytes)
        self.assertIsNotNone(op.after_bytes)
        self.assertLess(op.after_bytes, op.before_bytes)
        self.assertGreater(op.before_bytes - op.after_bytes, 0)
        self.assertEqual(self.temp_files(), [])

        # The closed worker's read-back path still serves the new library.
        self.assertEqual(len(self.worker.committed_rows()), 7)

    def test_keep_zero_deletes_all_details_but_keeps_ledger(self):
        self.push_path(self.a, 10)
        self.push_path(self.b, 10)
        self.close_library()
        op = self.run_reclaim(0, 0, limit=None)
        self.assertEqual(op.status, reclaim.SUCCEEDED, op.error)
        self.assertEqual(op.rows_after, 0)
        self.assertEqual(len(self.ordered_rows()), 0)
        ledger = op.to_dict()["ledger"]
        self.assertEqual(len(ledger), 20)
        self.assertTrue(all(not e["kept"] for e in ledger))
        self.assertEqual(self.temp_files(), [])

    def test_repeated_reclaim_carries_deleted_ids_forward(self):
        ids_a = self.push_path(self.a, 30)
        self.push_path(self.b, 0)  # no B rows
        self.close_library()

        op1 = self.run_reclaim(5, 0, limit=None)
        self.assertEqual(op1.status, reclaim.SUCCEEDED, op1.error)
        self.assertEqual(len(self.ordered_rows()), 5)

        op2 = self.run_reclaim(2, 0, limit=None)
        self.assertEqual(op2.status, reclaim.SUCCEEDED, op2.error)
        remaining = self.ordered_rows()
        self.assertEqual([r["reading_id"] for r in remaining], ids_a[-2:])

        ledger = op2.to_dict()["ledger"]
        self.assertEqual(len(ledger), 30)  # all original ids still listed
        kept = [e["id"] for e in ledger if e["kept"]]
        self.assertEqual(kept, ids_a[-2:])
        deleted = {e["id"] for e in ledger if not e["kept"]}
        self.assertEqual(deleted, set(ids_a[:-2]))
        # The 25 removed by run 1 stay deleted; the 3 trimmed by run 2 too.
        self.assertEqual(
            sum(1 for e in ledger if e["state"] == "deleted"), 28
        )


class TestReclaimFailures(ReclaimBase):
    def test_temp_limit_aborts_cleans_and_allows_retry(self):
        self.push_path(self.a, 40)
        self.push_path(self.b, 40)
        self.close_library()

        op = self.run_reclaim(10, 10, limit=1)
        self.assertEqual(op.status, reclaim.FAILED)
        self.assertEqual(op.error_code, reclaim.CODE_TEMP_LIMIT)
        self.assertIn("临时空间上限", op.error)
        self.assertGreater(op.temp_bytes_peak, 0)

        # This attempt's temp files are gone.
        self.assertEqual(self.temp_files(), [])
        # Original library is intact and still fully queryable.
        self.assertEqual(len(self.ordered_rows()), 80)
        conn = sqlite3.connect(self.db)
        try:
            tables = [
                r[0] for r in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'"
                ).fetchall()
            ]
        finally:
            conn.close()
        self.assertEqual(tables, ["readings"])

        # Retry with a sane cap succeeds.
        op2 = self.run_reclaim(10, 10, limit=64 * 1024 * 1024)
        self.assertEqual(op2.status, reclaim.SUCCEEDED, op2.error)
        self.assertEqual(op2.rows_after, 20)
        self.assertEqual(len(self.ordered_rows()), 20)
        self.assertEqual(self.temp_files(), [])

    def test_write_failure_cleans_temp_and_original_survives(self):
        self.push_path(self.a, 20)
        self.push_path(self.b, 20)
        self.close_library()

        with mock.patch("reclaim.os.replace",
                        side_effect=OSError("simulated disk write failure")):
            op = self.run_reclaim(2, 2, limit=64 * 1024 * 1024)
        self.assertEqual(op.status, reclaim.FAILED)
        self.assertEqual(op.error_code, reclaim.CODE_WRITE_FAILED)
        self.assertIn("写盘失败", op.error)
        self.assertEqual(self.temp_files(), [])
        self.assertEqual(len(self.ordered_rows()), 40)

        # Retry after the fault is gone.
        op2 = self.run_reclaim(2, 2, limit=None)
        self.assertEqual(op2.status, reclaim.SUCCEEDED, op2.error)
        self.assertEqual(op2.rows_after, 4)
        self.assertEqual(len(self.ordered_rows()), 4)

    def test_busy_rejected_while_running(self):
        fake = reclaim.ReclaimOp(
            "busy-1", self.db,
            {"collector_a": None, "collector_b": None}, None,
        )
        fake.status = reclaim.RUNNING
        with self.mgr._lock:
            self.mgr._op = fake
        with self.assertRaises(reclaim.ReclaimBusy):
            self.mgr.start({"collector_a": 1, "collector_b": 1}, None)

    def test_invalid_inputs_rejected(self):
        self.push_path(self.a, 3)
        self.close_library()
        with self.assertRaises(reclaim.ReclaimValidationError):
            self.mgr.preview({"collector_a": -1})
        with self.assertRaises(reclaim.ReclaimValidationError):
            self.mgr.start({"collector_a": "not-a-number"}, None)
        with self.assertRaises(reclaim.ReclaimValidationError):
            self.mgr.start({"collector_a": 1}, temp_limit_bytes=-10)
        with self.assertRaises(reclaim.ReclaimValidationError):
            self.mgr.start({"collector_a": 1}, temp_limit_bytes="big")

    def test_sweep_removes_only_stale_reclaim_temp_files(self):
        self.close_library()
        stale = os.path.join(self.tmp.name, "readings.db.reclaim-deadbeef.tmp")
        journal = stale + "-journal"
        keep = os.path.join(self.tmp.name, "readings.db")
        other = os.path.join(self.tmp.name, "readings-2.db")
        for p in (stale, journal, keep, other):
            with open(p, "wb") as fh:
                fh.write(b"x" * 16)
        removed = reclaim.sweep_stale_temp_files(self.tmp.name)
        self.assertIn(os.path.basename(stale), removed)
        self.assertIn(os.path.basename(journal), removed)
        self.assertFalse(os.path.exists(stale))
        self.assertFalse(os.path.exists(journal))
        # The live database and other generation files are untouched.
        self.assertTrue(os.path.exists(keep))
        self.assertTrue(os.path.exists(other))


if __name__ == "__main__":
    unittest.main(verbosity=2)
