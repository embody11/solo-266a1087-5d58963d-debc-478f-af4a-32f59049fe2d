"""Post-close SQLite library reclamation for the UPS drill page.

After the operator has normally closed the drill database they may trim the
current round's library on the same page: for each acquisition path they
state how many of the *latest* readings to keep.  "Latest" is decided by the
actual commit order (``committed_at`` plus ``rowid`` tie-break), so the other
rows are deleted.  The library is then rebuilt into a compact file to hand
free pages back to the data volume.

Safety invariants implemented here:

1. The original database is never mutated in place.  The retained rows are
   copied into a staging file in the *same directory* (hence the same volume)
   as the database, verified with ``PRAGMA integrity_check`` and a row count,
   and only then atomically swapped with ``os.replace``.  A reader opening the
   database at any moment therefore sees either the complete pre-reclaim
   library or the complete post-reclaim one - never a half-deleted table.
2. Every temporary file belonging to one attempt is metered by its current
   on-disk length and the summed total is checked against the operator's
   temporary-space cap before and after every write stage (small batches
   keep SQLite's own journal growth bounded).  A cap breach raises
   :class:`TempLimitExceeded`; any ``OSError``/``sqlite3.Error`` becomes
   :class:`ReclaimWriteFailed`.  Both paths close the staging connection and
   remove this attempt's temp files.  The original database is untouched and
   the attempt can simply be retried (with a larger cap or smaller keeps).
3. Deleted reading ids are not lost: the manager keeps a round ledger for
   every attempt (returned by the status API and rendered on the page) with a
   ``kept``/``deleted`` marker, and the drill engine's in-memory committed
   lists keep the same round ledger for the lifetime of the process.  The
   rebuilt database itself contains only the retained ``readings`` rows, so
   the compacted file is genuinely smaller.  (The ledger is deliberately not
   stored as an extra SQLite table: its rows would eat the very space the
   operation is meant to reclaim.)
"""

from __future__ import annotations

import os
import sqlite3
import threading
import time
import uuid
from typing import Dict, List, Optional

# Operation / op lifecycle
IDLE = "idle"
RUNNING = "running"
SUCCEEDED = "succeeded"
FAILED = "failed"

# Failure codes surfaced to the page
CODE_TEMP_LIMIT = "temp_limit"
CODE_WRITE_FAILED = "write_failed"
CODE_ERROR = "error"

READINGS_DDL = """
CREATE TABLE IF NOT EXISTS readings (
    reading_id   TEXT NOT NULL UNIQUE,
    collector    TEXT NOT NULL,
    value        REAL NOT NULL,
    created_at   REAL NOT NULL,
    committed_at REAL NOT NULL
)
"""

INSERT_READING = (
    "INSERT INTO readings "
    "(reading_id, collector, value, created_at, committed_at) "
    "VALUES (?, ?, ?, ?, ?)"
)

# Rows per transaction while rebuilding: bounds the rollback-journal size
# and makes the budget meter observe growth frequently.
BATCH_ROWS = 25


class ReclaimError(Exception):
    """Base class for reclaim failures that carry a stable ``code``."""

    code = "reclaim_error"


class ReclaimBusy(ReclaimError):
    """Another reclaim attempt is still running."""

    code = "busy"


class ReclaimValidationError(ReclaimError):
    """The operator's keep counts or space cap are invalid."""

    code = "invalid"


class TempLimitExceeded(ReclaimError):
    """Summed length of this attempt's temp files crossed the cap."""

    code = CODE_TEMP_LIMIT

    def __init__(self, limit: int, measured: int, stage: str = ""):
        self.limit = limit
        self.measured = measured
        self.stage = stage
        where = f"（阶段：{stage}）" if stage else ""
        super().__init__(
            f"整理临时文件按长度合计已达 {measured} 字节，超过临时空间上限 "
            f"{limit} 字节{where}；本次临时文件将被清理，可调高上限或减少保留笔数后重试。"
        )


class ReclaimWriteFailed(ReclaimError):
    """A disk write / SQLite operation failed; temp files are cleaned."""

    code = CODE_WRITE_FAILED


def _now() -> float:
    return time.time()


def _ts(value: Optional[float]) -> Optional[float]:
    if value is None:
        return None
    return round(value, 3)


def _safe_size(path: Optional[str]) -> Optional[int]:
    if not path:
        return None
    try:
        return os.path.getsize(path)
    except OSError:
        return None


def sweep_stale_temp_files(data_dir: str) -> List[str]:
    """Remove reclaim temp files left by a previous (dead) process.

    Reclaim runs only inside the Flask process and its temp names all carry
    the ``.reclaim-<op_id>`` marker, so at drill/process startup no live op
    can own such files.  Returns the removed file names (best effort).
    """
    removed: List[str] = []
    try:
        names = os.listdir(data_dir)
    except OSError:
        return removed
    for name in names:
        if ".reclaim-" not in name:
            continue
        path = os.path.join(data_dir, name)
        try:
            if os.path.isfile(path) or os.path.islink(path):
                os.remove(path)
                removed.append(name)
        except OSError:
            pass
    return removed


class ReclaimOp:
    """Mutable state of one reclaim attempt (published as plain dict)."""

    def __init__(self, op_id: str, db_path: str,
                 keep_requested: Dict[str, Optional[int]],
                 temp_limit_bytes: Optional[int],
                 prior_ledger: Optional[List[dict]] = None):
        self.op_id = op_id
        self.db_path = db_path
        self.keep_requested = dict(keep_requested)
        self.temp_limit_bytes = temp_limit_bytes
        self.prior_ledger: List[dict] = list(prior_ledger or [])
        self.status = RUNNING
        self.started_at = _now()
        self.finished_at: Optional[float] = None
        self.before_bytes: Optional[int] = _safe_size(db_path)
        self.after_bytes: Optional[int] = None
        self.temp_bytes = 0
        self.temp_bytes_peak = 0
        self.rows_before = 0
        self.rows_after = 0
        self.keep_effective: Dict[str, int] = {}
        self.deleted_counts: Dict[str, int] = {}
        self.ledger: List[dict] = []
        self.error_code: Optional[str] = None
        self.error: Optional[str] = None
        self.tmp_path: Optional[str] = None
        self.temp_paths: List[str] = []

    def to_dict(self) -> dict:
        freed = None
        if self.before_bytes is not None and self.after_bytes is not None:
            freed = max(0, self.before_bytes - self.after_bytes)
        return {
            "op_id": self.op_id,
            "status": self.status,
            "started_at": _ts(self.started_at),
            "finished_at": _ts(self.finished_at),
            "keep_requested": dict(self.keep_requested),
            "temp_limit_bytes": self.temp_limit_bytes,
            "before_bytes": self.before_bytes,
            "after_bytes": self.after_bytes,
            "freed_bytes": freed,
            "temp_bytes": self.temp_bytes,
            "temp_bytes_peak": self.temp_bytes_peak,
            "rows_before": self.rows_before,
            "rows_after": self.rows_after,
            "keep_effective": dict(self.keep_effective),
            "deleted_counts": dict(self.deleted_counts),
            "error_code": self.error_code,
            "error": self.error,
            "ledger": [
                {
                    "id": e["reading_id"],
                    "collector": e["collector"],
                    "commit_seq": e["commit_seq"],
                    "committed_at": _ts(e["committed_at"]),
                    "kept": e["state"] == "kept",
                    "state": e["state"],
                    "reclaimed_at": _ts(e.get("reclaimed_at")),
                    "reclaim_op": e.get("reclaim_op"),
                }
                for e in self.ledger
            ],
        }


class ReclaimManager:
    """Runs at most one reclaim attempt at a time, in a daemon thread."""

    def __init__(self, path_provider,
                 collectors: tuple[str, ...] = ("collector_a", "collector_b")):
        self._path_provider = path_provider
        self.collectors = tuple(collectors)
        self._lock = threading.RLock()
        self._op: Optional[ReclaimOp] = None
        self._thread: Optional[threading.Thread] = None

    # -- public API -------------------------------------------------------
    def current_path(self) -> str:
        return self._path_provider()

    def is_running(self) -> bool:
        with self._lock:
            return self._op is not None and self._op.status == RUNNING

    def status(self) -> dict:
        with self._lock:
            op = self._op
            op_dict = op.to_dict() if op is not None else None
            path = None
            try:
                path = self._path_provider()
            except Exception:  # pragma: no cover - provider never fails in app
                path = None
        db_bytes = _safe_size(path)
        counts = self._counts(path) if path else {}
        return {
            "status": op.status if op is not None else IDLE,
            "running": op is not None and op.status == RUNNING,
            "db_path": path,
            "db_bytes": db_bytes,
            "db_counts": counts,
            "op": op_dict,
        }

    def reset(self) -> None:
        """Forget the last attempt (used by the drill reset endpoint)."""
        with self._lock:
            if self._op is not None and self._op.status == RUNNING:
                raise ReclaimBusy("整理正在进行，不能重置")
            self._op = None
            self._thread = None

    def preview(self, keep: Dict[str, Optional[int]]) -> dict:
        """Compute the keep/delete plan without touching the database."""
        keep = self._normalize_keep(keep)
        path = self.current_path()
        rows = self._read_rows(path)
        plan, _keep_ids = self._plan(rows, keep)
        return {
            "db_path": path,
            "db_bytes": _safe_size(path),
            "rows_total": len(rows),
            "collectors": plan,
        }

    def start(self, keep: Dict[str, Optional[int]],
              temp_limit_bytes: Optional[int]) -> dict:
        """Validate and launch a reclaim attempt in a background thread."""
        keep = self._normalize_keep(keep)
        limit = self._coerce_limit(temp_limit_bytes)
        path = self.current_path()
        if not os.path.exists(path):
            raise ReclaimValidationError(f"数据库文件不存在: {path}")
        with self._lock:
            if self._op is not None and self._op.status == RUNNING:
                raise ReclaimBusy("已有整理任务正在进行，请等待其结束")
            prior_ledger = list(self._op.ledger) if self._op is not None else []
            op = ReclaimOp(
                op_id=uuid.uuid4().hex[:12],
                db_path=path,
                keep_requested=keep,
                temp_limit_bytes=limit,
                prior_ledger=prior_ledger,
            )
            self._op = op
            self._thread = threading.Thread(
                target=self._run_safe, args=(op,),
                name=f"reclaim-{op.op_id}", daemon=True,
            )
            self._thread.start()
            return op.to_dict()

    def wait_done(self, timeout: float = 30.0) -> ReclaimOp:
        """Test helper: block until the current attempt reaches a terminal state."""
        with self._lock:
            thread = self._thread
        if thread is not None:
            thread.join(timeout)
        with self._lock:
            if self._op is None:
                raise AssertionError("no reclaim op")
            return self._op

    # -- validation / planning -------------------------------------------
    def _normalize_keep(self, keep: Optional[Dict[str, Optional[int]]]
                        ) -> Dict[str, Optional[int]]:
        keep = keep or {}
        out: Dict[str, Optional[int]] = {}
        for name in self.collectors:
            if name not in keep:
                out[name] = None  # None => keep every current row of path
                continue
            raw = keep[name]
            if raw is None:
                out[name] = None
                continue
            if isinstance(raw, bool):
                raise ReclaimValidationError(f"{name} 的保留笔数必须是非负整数")
            try:
                n = int(raw)
            except (TypeError, ValueError):
                raise ReclaimValidationError(f"{name} 的保留笔数必须是整数")
            if n < 0:
                raise ReclaimValidationError(f"{name} 的保留笔数不能为负数")
            out[name] = n
        return out

    @staticmethod
    def _coerce_limit(value: Optional[int]) -> Optional[int]:
        if value is None:
            return None
        if isinstance(value, bool):
            raise ReclaimValidationError("临时空间上限必须是非负整数（字节）")
        try:
            n = int(value)
        except (TypeError, ValueError):
            raise ReclaimValidationError("临时空间上限必须是整数（字节）")
        if n < 0:
            raise ReclaimValidationError("临时空间上限不能为负数")
        return n

    @staticmethod
    def _read_rows(path: str) -> List[dict]:
        """Read all readings in actual commit order."""
        conn = sqlite3.connect(path)
        try:
            conn.row_factory = sqlite3.Row
            try:
                # Fold any WAL frames into the main file so the source is a
                # clean, complete snapshot before we copy it.
                conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            except sqlite3.Error:
                pass
            rows = conn.execute(
                "SELECT rowid AS _rowid, reading_id, collector, value, "
                "created_at, committed_at FROM readings "
                "ORDER BY committed_at ASC, rowid ASC"
            ).fetchall()
            return [dict(r) for r in rows]
        finally:
            conn.close()

    def _counts(self, path: str) -> Dict[str, int]:
        counts = {name: 0 for name in self.collectors}
        try:
            conn = sqlite3.connect(path)
            try:
                conn.execute("PRAGMA query_only=ON")
                cur = conn.execute(
                    "SELECT collector, COUNT(*) FROM readings GROUP BY collector"
                )
                for collector, n in cur.fetchall():
                    if collector in counts:
                        counts[collector] = int(n)
            finally:
                conn.close()
        except sqlite3.Error:
            pass
        return counts

    def _plan(self, rows: List[dict],
              keep: Dict[str, Optional[int]]) -> tuple[dict, set[str]]:
        groups: Dict[str, List[dict]] = {name: [] for name in self.collectors}
        for row in rows:
            groups.setdefault(row["collector"], []).append(row)
        plan: Dict[str, dict] = {}
        keep_ids: set[str] = set()
        for name in self.collectors:
            group = groups.get(name, [])
            requested = keep.get(name)
            if requested is None:
                effective = len(group)
            else:
                effective = min(requested, len(group))
            kept = group[-effective:] if effective > 0 else []
            kept_ids = [r["reading_id"] for r in kept]
            deleted_ids = [r["reading_id"] for r in group[:len(group) - effective]]
            keep_ids.update(kept_ids)
            plan[name] = {
                "total": len(group),
                "requested": requested,
                "keep": effective,
                "delete": len(group) - effective,
                "keep_ids": kept_ids,
                "delete_ids": deleted_ids,
            }
        # A row whose collector is unknown to this manager is never kept by
        # a per-path rule; surface it in an "other" bucket for transparency.
        for collector, group in groups.items():
            if collector not in plan:
                plan[collector] = {
                    "total": len(group), "requested": None,
                    "keep": 0, "delete": len(group),
                    "keep_ids": [],
                    "delete_ids": [r["reading_id"] for r in group],
                }
        return plan, keep_ids

    # -- budget metering --------------------------------------------------
    def _temp_paths(self, op: ReclaimOp) -> List[str]:
        if not op.tmp_path:
            return list(op.temp_paths)
        return [
            op.tmp_path,
            op.tmp_path + "-journal",
            op.tmp_path + "-wal",
            op.tmp_path + "-shm",
        ]

    def _measure_temp(self, op: ReclaimOp) -> int:
        total = 0
        for path in self._temp_paths(op):
            try:
                total += os.path.getsize(path)
            except OSError:
                pass
        # Catch any stray sidecar carrying this attempt's unique id.
        if op.tmp_path:
            directory = os.path.dirname(op.db_path) or "."
            prefix = os.path.basename(op.tmp_path)
            try:
                for name in os.listdir(directory):
                    if name.startswith(prefix) and name not in (
                        os.path.basename(p) for p in self._temp_paths(op)
                    ):
                        candidate = os.path.join(directory, name)
                        if os.path.isfile(candidate):
                            try:
                                total += os.path.getsize(candidate)
                            except OSError:
                                pass
            except OSError:
                pass
        op.temp_bytes = total
        if total > op.temp_bytes_peak:
            op.temp_bytes_peak = total
        return total

    def _enforce_budget(self, op: ReclaimOp, stage: str = "",
                        projected: int = 0) -> None:
        measured = self._measure_temp(op)
        limit = op.temp_limit_bytes
        if limit is not None and measured + projected > limit:
            raise TempLimitExceeded(limit=limit, measured=measured, stage=stage)

    def _cleanup_temp(self, op: ReclaimOp) -> None:
        paths = list(self._temp_paths(op))
        if op.tmp_path:
            directory = os.path.dirname(op.db_path) or "."
            prefix = os.path.basename(op.tmp_path)
            try:
                for name in os.listdir(directory):
                    if name.startswith(prefix):
                        paths.append(os.path.join(directory, name))
            except OSError:
                pass
        for path in dict.fromkeys(paths):
            try:
                if os.path.isfile(path):
                    os.remove(path)
            except OSError:
                pass
        op.temp_bytes = 0

    # -- execution --------------------------------------------------------
    def _run_safe(self, op: ReclaimOp) -> None:
        try:
            self._run(op)
        except Exception as exc:  # pragma: no cover - _run handles its errors
            self._fail(op, CODE_ERROR, f"整理线程异常: {exc!r}")

    def _fail(self, op: ReclaimOp, code: str, message: str) -> None:
        op.status = FAILED
        op.error_code = code
        op.error = message
        op.finished_at = _now()

    def _run(self, op: ReclaimOp) -> None:
        tmp_path = f"{op.db_path}.reclaim-{op.op_id}.tmp"
        op.tmp_path = tmp_path
        op.temp_paths = [tmp_path]
        dst: Optional[sqlite3.Connection] = None
        try:
            op.before_bytes = _safe_size(op.db_path)
            self._enforce_budget(op, stage="启动")

            rows = self._read_rows(op.db_path)
            op.rows_before = len(rows)
            plan, keep_ids = self._plan(rows, op.keep_requested)
            op.keep_effective = {
                name: plan[name]["keep"] for name in self.collectors
                if name in plan
            }
            op.deleted_counts = {
                name: plan[name]["delete"] for name in self.collectors
                if name in plan
            }

            # Build the round ledger (manager memory + page API).  It keeps
            # every id of the round with its kept/deleted marker, including
            # ids removed by earlier attempts carried via op.prior_ledger.
            prior_ledger = op.prior_ledger
            prior_by_id = {e["reading_id"]: e for e in prior_ledger}
            ledger_entries: List[dict] = []
            for idx, row in enumerate(rows):
                old = prior_by_id.get(row["reading_id"])
                seq = int(old["commit_seq"]) if old is not None else idx
                kept = row["reading_id"] in keep_ids
                if kept:
                    state = "kept"
                    reclaimed_at = None
                    reclaim_op = None
                else:
                    state = "deleted"
                    reclaimed_at = _now()
                    reclaim_op = op.op_id
                ledger_entries.append({
                    "reading_id": row["reading_id"],
                    "collector": row["collector"],
                    "commit_seq": seq,
                    "committed_at": row["committed_at"],
                    "state": state,
                    "reclaimed_at": reclaimed_at
                    if reclaimed_at is not None
                    else (old.get("reclaimed_at") if old else None),
                    "reclaim_op": reclaim_op or (old.get("reclaim_op") if old else None),
                })
            # ids deleted by earlier reclaims are no longer in readings but
            # must stay in the round ledger.
            current_ids = {r["reading_id"] for r in rows}
            for entry in prior_ledger:
                if entry["reading_id"] not in current_ids:
                    ledger_entries.append(dict(entry))
            ledger_entries.sort(key=lambda e: (int(e["commit_seq"]), e["reading_id"]))
            op.ledger = ledger_entries

            # Fresh staging file on the same volume.  DELETE journal mode
            # keeps the temp footprint to the staging file plus a short-lived
            # rollback journal that is removed at every commit.  The staging
            # database contains ONLY the retained readings, so the swapped
            # file is a genuinely compacted library.
            if os.path.exists(tmp_path):
                os.remove(tmp_path)
            dst = sqlite3.connect(tmp_path)
            dst.execute("PRAGMA journal_mode=DELETE")
            dst.execute("PRAGMA synchronous=FULL")
            dst.execute(READINGS_DDL)
            dst.commit()
            self._enforce_budget(op, stage="建表")

            kept_rows = [r for r in rows if r["reading_id"] in keep_ids]
            for start in range(0, len(kept_rows), BATCH_ROWS):
                batch = kept_rows[start:start + BATCH_ROWS]
                self._enforce_budget(
                    op, stage="写入保留读数",
                    projected=len(batch) * 256 + 4096,
                )
                dst.executemany(
                    INSERT_READING,
                    [(r["reading_id"], r["collector"], r["value"],
                      r["created_at"], r["committed_at"]) for r in batch],
                )
                dst.commit()
                self._enforce_budget(op, stage="提交保留读数")

            # Verify the candidate library before it becomes the library.
            integrity = dst.execute("PRAGMA integrity_check").fetchone()[0]
            if integrity != "ok":
                raise ReclaimWriteFailed(f"整理后完整性检查未通过: {integrity}")
            after_count = dst.execute(
                "SELECT COUNT(*) FROM readings"
            ).fetchone()[0]
            if after_count != len(kept_rows):
                raise ReclaimWriteFailed(
                    f"整理后条数不符: 期望 {len(kept_rows)}，实际 {after_count}"
                )
            dst.commit()
            dst.close()
            dst = None
            self._enforce_budget(op, stage="替换前")

            # Atomic commit point: readers see old file until this rename,
            # new complete file afterwards.  Same directory => same volume.
            os.replace(tmp_path, op.db_path)

            # The source connection is closed by _read_rows; remove any stale
            # WAL/sidecar names left from the old journal mode so they cannot
            # sit on the volume as orphan temp files.
            for suffix in ("-wal", "-shm", "-journal"):
                sidecar = op.db_path + suffix
                try:
                    if os.path.isfile(sidecar):
                        os.remove(sidecar)
                except OSError:
                    pass

            op.after_bytes = _safe_size(op.db_path)
            op.rows_after = after_count
            op.temp_bytes = 0
            op.status = SUCCEEDED
            op.finished_at = _now()
        except TempLimitExceeded as exc:
            self._fail(op, CODE_TEMP_LIMIT, str(exc))
        except (sqlite3.Error, OSError) as exc:
            self._fail(op, CODE_WRITE_FAILED,
                       f"整理过程中写盘失败: {exc!r}。本次临时文件已清理，"
                       f"原库明细仍可查询，可重试整理。")
        except ReclaimError as exc:
            self._fail(op, exc.code, str(exc))
        except Exception as exc:  # defensive: never leave the op "running"
            self._fail(op, CODE_ERROR, f"整理失败: {exc!r}")
        finally:
            if dst is not None:
                try:
                    dst.close()
                except sqlite3.Error:
                    pass
            self._cleanup_temp(op)
            if op.finished_at is None:
                op.finished_at = _now()
