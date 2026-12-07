"""End-to-end self-test for post-close SQLite reclamation over HTTP.

Covers the operator story from the requirement:

  1. run the drill to a normal close with many committed readings on both paths;
  2. preview then run reclamation keeping the last N per path (commit order);
  3. verify the page-facing APIs show before/after bytes, a real shrink,
     exact kept ids, and deleted ids still present in the round ledger;
  4. hammer /api/readings concurrently while the rebuild runs and assert every
     response is a complete pre or post snapshot;
  5. trigger a temporary-space cap failure, verify temp files are removed and
     the original library stays queryable;
  6. retry with an adequate cap and verify success.

Usage:
  RECLAIM_BASE=http://127.0.0.1:8099 python3 tests/reclaim_e2e.py
(DRILL_BASE is accepted as a fallback; the script only needs stdlib.)
"""

import json
import os
import sys
import threading
import time
import urllib.error
import urllib.request

BASE = os.environ.get("RECLAIM_BASE") or os.environ.get("DRILL_BASE") or \
    "http://127.0.0.1:8099"
PUSH_PER_PATH = int(os.environ.get("RECLAIM_PUSH_PER_PATH", "90"))
KEEP_A = 10
KEEP_B = 10
TINY_LIMIT_BYTES = 256


def call(path, payload=None, method="GET", timeout=15):
    data = json.dumps(payload).encode() if payload is not None else None
    req = urllib.request.Request(
        BASE + path, data=data,
        headers={"Content-Type": "application/json"},
        method=method or ("POST" if data is not None else "GET"),
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as res:
            raw = res.read().decode()
            try:
                return res.status, json.loads(raw)
            except json.JSONDecodeError:
                return res.status, {"raw": raw}
    except urllib.error.HTTPError as exc:
        body = exc.read().decode()
        try:
            return exc.code, json.loads(body)
        except json.JSONDecodeError:
            return exc.code, {"raw": body}


def wait_reclaim(timeout=40):
    end = time.time() + timeout
    last = None
    while time.time() < end:
        _, body = call("/api/reclaim/status")
        last = body
        op = body.get("op") or {}
        if op.get("status") in ("succeeded", "failed"):
            return body
        time.sleep(0.02)
    raise AssertionError(f"reclaim did not finish: {last}")


def wait_state(want, timeout=15):
    end = time.time() + timeout
    while time.time() < end:
        _, snap = call("/api/state")
        if snap["state"] == want:
            return snap
        time.sleep(0.05)
    _, snap = call("/api/state")
    raise AssertionError(f"state {snap['state']} != {want}")


class ConcurrentReader(threading.Thread):
    """Polls /api/readings during a reclaim and records snapshot sizes."""

    def __init__(self):
        super().__init__(daemon=True)
        self.counts = []
        self.errors = 0
        self.stop_flag = False
        self._lock = threading.Lock()

    def run(self):
        while not self.stop_flag:
            try:
                code, body = call("/api/readings", timeout=5)
                if code == 200:
                    with self._lock:
                        self.counts.append(len(body.get("committed", [])))
                else:
                    self.errors += 1
            except Exception:
                self.errors += 1
            time.sleep(0.002)

    def stop(self):
        self.stop_flag = True
        self.join(timeout=5)

    def summary(self):
        with self._lock:
            from collections import Counter
            return dict(Counter(self.counts)), self.errors, len(self.counts)


def main():
    failures = []

    def check(cond, label):
        print(("  PASS  " if cond else "  FAIL  ") + label)
        if not cond:
            failures.append(label)

    print(f"== reclaim e2e against {BASE} ==")

    # Page and static assets are served.
    code, _ = call("/", method="GET")
    check(code == 200, "首页 / 返回 200")
    for asset in ("/static/app.js", "/static/style.css"):
        code, _ = call(asset, method="GET")
        check(code == 200, f"静态资源 {asset} 返回 200")

    # Fresh round with fast writes and a generous countdown.
    code, _ = call("/api/reset", {}, "POST")
    check(code == 200, "重置演练成功")
    code, snap = call("/api/configure", {
        "countdown_s": 120, "close_reserve_s": 5,
        "delays": {"collector_a": 0, "collector_b": 0},
    }, "POST")
    check(code == 200, f"参数应用成功: {snap.get('countdown_s')}s")

    code, snap = call("/api/alarm", {}, "POST")
    check(code == 200 and snap["state"] == "alarmed", "告警触发，两路开始采集")

    pushed_ids = {"collector_a": [], "collector_b": []}
    for i in range(PUSH_PER_PATH):
        for name, base in (("collector_a", 20.0), ("collector_b", 60.0)):
            code, res = call(f"/api/push/{name}", {"value": round(base + i * 0.1, 2)}, "POST")
            if code == 200 and res.get("reading", {}).get("id"):
                pushed_ids[name].append(res["reading"]["id"])
    check(len(pushed_ids["collector_a"]) == PUSH_PER_PATH and
          len(pushed_ids["collector_b"]) == PUSH_PER_PATH,
          f"两路各试送 {PUSH_PER_PATH} 笔已受理")

    # Wait for all rows to land in SQLite.
    pre_count = 0
    end = time.time() + 20
    while time.time() < end:
        _, rows_body = call("/api/readings")
        pre_rows = rows_body["committed"]
        pre_count = len(pre_rows)
        if pre_count >= PUSH_PER_PATH * 2:
            break
        time.sleep(0.1)
    check(pre_count >= PUSH_PER_PATH * 2, f"SQLite 落库 {pre_count} 条（>= {PUSH_PER_PATH * 2}）")

    # Stop both paths, drain and close normally.
    call("/api/stop/collector_a", {}, "POST")
    call("/api/stop/collector_b", {}, "POST")
    end = time.time() + 15
    snap = None
    while time.time() < end:
        _, snap = call("/api/state")
        if snap["both_stopped"]:
            break
        time.sleep(0.05)
    check(snap and snap["both_stopped"], "两路均已停收并排空")
    code, close_snap = call("/api/close", {}, "POST")
    check(code == 200 and close_snap["state"] == "closed", "正常关库成功")

    # Post-close read is the authoritative complete pre-reclaim library.
    _, pre_rows_body = call("/api/readings")
    pre_rows = pre_rows_body["committed"]
    pre_count = len(pre_rows)
    check(pre_count >= PUSH_PER_PATH * 2,
          f"关库后库内共 {pre_count} 条（含两路自动采集，>= {PUSH_PER_PATH * 2}）")

    _, status = call("/api/reclaim/status")
    check(status["enabled"] is True, "关库后整理面板可用 (enabled=true)")
    db_dir = os.path.dirname(status.get("db_path") or "")

    # Preview -> authoritative keep plan.
    code, plan = call("/api/reclaim/preview",
                      {"keep_a": KEEP_A, "keep_b": KEEP_B}, "POST")
    check(code == 200, "预览整理计划成功")
    pa = plan["collectors"]["collector_a"]
    pb = plan["collectors"]["collector_b"]
    expected_keep = set(pa["keep_ids"]) | set(pb["keep_ids"])
    check(pa["keep"] == KEEP_A and pb["keep"] == KEEP_B,
          f"预览按提交顺序取各路最后 {KEEP_A}/{KEEP_B} 笔 "
          f"(A 现有 {pa['total']} 删 {pa['delete']}; B 现有 {pb['total']} 删 {pb['delete']})")
    pre_ids = [r["reading_id"] for r in pre_rows]

    # Concurrent detail readers during the real reclaim.
    reader = ConcurrentReader()
    reader.start()
    code, _ = call("/api/reclaim/run", {
        "keep_a": KEEP_A, "keep_b": KEEP_B,
        "temp_limit_bytes": 256 * 1024 * 1024,
    }, "POST")
    check(code == 200, "整理任务已启动（256 MiB 临时上限）")
    body = wait_reclaim()
    reader.stop()
    first_op = body["op"]
    op = first_op
    check(op["status"] == "succeeded", f"首次整理成功: {op.get('error')}")
    if op["status"] != "succeeded":
        print("  op:", json.dumps(op, ensure_ascii=False)[:800])
        sys.exit(1)

    check(op["rows_after"] == KEEP_A + KEEP_B,
          f"整理后读数 {op['rows_after']} 条 == {KEEP_A + KEEP_B}")
    check(op["before_bytes"] and op["after_bytes"] and
          op["after_bytes"] < op["before_bytes"],
          f"库文件字节数下降: {op['before_bytes']} -> {op['after_bytes']} "
          f"(回收 {op['freed_bytes']} 字节)")
    check(op["freed_bytes"] and op["freed_bytes"] > 0, "页面统计实际回收字节 > 0")

    # Post-reclaim details match the plan exactly.
    _, rows_body = call("/api/readings")
    post_rows = rows_body["committed"]
    post_ids = {r["reading_id"] for r in post_rows}
    check(len(post_rows) == KEEP_A + KEEP_B, f"明细查询返回整理后 {len(post_rows)} 条")
    check(post_ids == expected_keep, "库内保留编号与预览的各路最后几笔完全一致")

    # Every pre-round id remains in the round ledger with markers.
    ledger = op["ledger"]
    check(len(ledger) == len(set(pre_ids)),
          f"台账记录本轮全部 {len(set(pre_ids))} 个编号（实际 {len(ledger)}）")
    ledger_ids = {e["id"] for e in ledger}
    check(set(pre_ids) <= ledger_ids, "整理前的全部编号都在本轮台账中")
    kept_flags = {e["id"]: e["kept"] for e in ledger}
    check(all(kept_flags[i] for i in expected_keep) and
          all(not kept_flags[i] for i in set(pre_ids) - expected_keep),
          "台账标记正确：保留=最后几笔，其余=已删")

    # The drill page's own committed lists still carry deleted ids.
    _, state = call("/api/state")
    card_committed = set()
    for c in state["collectors"]:
        card_committed.update(c["committed"])
    deleted_sample = list(set(pre_ids) - expected_keep)[:5]
    check(all(i in card_committed for i in deleted_sample),
          "已删读数编号仍出现在页面本轮「已落库」清单中")

    # Concurrent queries never observed a half-deleted intermediate state.
    counts, rerrs, nsamp = reader.summary()
    allowed = {pre_count, KEEP_A + KEEP_B}
    weird = [c for c in counts if c not in allowed]
    check(rerrs == 0 and not weird,
          f"整理期间 {nsamp} 次并发明细查询均为完整快照，条数只出现 "
          f"{sorted(counts)}（允许 {sorted(allowed)}），错误 {rerrs}")
    print(f"      并发查询样本分布: {counts}")

    # No temp files left in the data directory after success.
    if db_dir and os.path.isdir(db_dir):
        leftovers = [n for n in os.listdir(db_dir) if ".reclaim-" in n]
        check(not leftovers, f"成功后数据目录无整理临时文件（{leftovers}）")
    else:
        print("  INFO  数据目录不在本机，跳过临时文件磁盘核对")

    # --- Temporary-space insufficiency -------------------------------------
    code, _ = call("/api/reclaim/run", {
        "keep_a": 5, "keep_b": 5,
        "temp_limit_bytes": TINY_LIMIT_BYTES,
    }, "POST")
    check(code == 200, "极小临时上限的整理请求已受理")
    body = wait_reclaim()
    op = body["op"]
    check(op["status"] == "failed" and op["error_code"] == "temp_limit",
          f"临时空间不足时整理失败且错误码 temp_limit（status={op['status']}, "
          f"code={op.get('error_code')}）")
    check("上限" in (op.get("error") or ""), "失败原因说明临时上限")
    check(op.get("temp_bytes", 0) == 0, "失败后本次临时文件合计归零（已清理）")

    if db_dir and os.path.isdir(db_dir):
        leftovers = [n for n in os.listdir(db_dir) if ".reclaim-" in n]
        check(not leftovers, f"空间不足后本次临时文件已清掉（剩余 {leftovers}）")

    # Original library (post first reclaim) details are still queryable.
    _, rows_body = call("/api/readings")
    check(len(rows_body["committed"]) == KEEP_A + KEEP_B,
          f"失败后原库明细仍可查，仍是完整整理后结果 {KEEP_A + KEEP_B} 条 "
          f"（实际 {len(rows_body['committed'])}）")

    # --- Retry with an adequate cap (form-style MB field) ------------------
    code, _ = call("/api/reclaim/run", {
        "keep_a": 5, "keep_b": 5, "temp_limit_mb": 64,
    }, "POST")
    check(code == 200, "调整上限后重试请求已受理")
    body = wait_reclaim()
    op = body["op"]
    check(op["status"] == "succeeded", f"重试整理成功: {op.get('error')}")
    check(op["rows_after"] == 10, f"重试后保留 10 条（实际 {op.get('rows_after')}）")
    _, rows_body = call("/api/readings")
    check(len(rows_body["committed"]) == 10, "重试后明细查询为 10 条")
    # The ledger across retries still names the whole round.
    check(len({e["id"] for e in op["ledger"]}) == len(set(pre_ids)),
          "重试后台账仍包含本轮全部编号（含前两次删除的编号）")
    kept_now = {e["id"] for e in op["ledger"] if e["kept"]}
    _, latest_plan = call("/api/reclaim/preview", {"keep_a": 5, "keep_b": 5}, "POST")
    # Preview now runs against the 10-row library; its keep ids must match.
    preview_now = set(latest_plan["collectors"]["collector_a"]["keep_ids"]) | \
        set(latest_plan["collectors"]["collector_b"]["keep_ids"])
    check(kept_now == preview_now and len(kept_now) == 10,
          "重试保留集合与当前库按提交顺序的最后 5+5 笔一致")

    if db_dir and os.path.isdir(db_dir):
        leftovers = [n for n in os.listdir(db_dir) if ".reclaim-" in n]
        check(not leftovers, f"重试成功后无临时文件残留（{leftovers}）")

    print("\n== byte accounting ==")
    print(f"  first reclaim : {first_op['before_bytes']} -> "
          f"{first_op['after_bytes']} bytes (freed {first_op['freed_bytes']})")
    print(f"  retry reclaim : {op['before_bytes']} -> {op['after_bytes']} bytes "
          f"(freed {op['freed_bytes']})")
    print("RESULT:", "ALL CHECKS PASSED" if not failures else f"FAILED: {failures}")
    return 0 if not failures else 1


if __name__ == "__main__":
    sys.exit(main())
