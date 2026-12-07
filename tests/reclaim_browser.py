"""Browser self-test for the post-close SQLite reclamation page (Playwright).

Drives the REAL operator page end to end:

  reset -> fast parameters -> alarm -> bulk readings (same-origin fetch in
  page context) -> stop both paths -> 确认关库 -> fill keep counts + temp cap
  -> 预览 -> 开始整理 (assert before/after bytes, ledger tags, details table)
  -> set a tiny temp cap and retry through the UI (assert failure banner,
  temp cleanup messaging, details still complete) -> raise the cap and retry
  (assert success).  Also asserts there are no frontend JS errors.

Run against a started stack, e.g.:

  docker compose up --build          # serves http://localhost:8080
  RECLAIM_BASE=http://127.0.0.1:8080 \
    python3 tests/reclaim_browser.py

or the local dev server on 8099:
  RECLAIM_BASE=http://127.0.0.1:8099 python3 tests/reclaim_browser.py

Requires: pip install playwright && playwright install chromium
"""

import os
import sys
import time

from playwright.sync_api import sync_playwright

BASE = os.environ.get("RECLAIM_BASE") or os.environ.get("DRILL_BASE") or \
    "http://127.0.0.1:8099"
PUSH_PER_PATH = int(os.environ.get("RECLAIM_BROWSER_PUSH", "60"))


def main():
    failures = []

    def check(cond, label):
        print(("  PASS  " if cond else "  FAIL  ") + label)
        if not cond:
            failures.append(label)

    with sync_playwright() as p:
        browser = p.chromium.launch()
        page = browser.new_page(viewport={"width": 1400, "height": 1000})
        errors = []
        page.on("pageerror", lambda exc: errors.append(str(exc)))

        page.goto(BASE, wait_until="domcontentloaded")
        page.wait_for_timeout(500)

        # --- Fresh round with fast writes via the real form ---------------
        page.click("#btn-reset")
        page.wait_for_timeout(1000)  # reset reloads the page
        page.fill("#countdown", "120")
        page.fill("#reserve", "5")
        page.fill("#delay-collector_a", "0")
        page.fill("#delay-collector_b", "0")
        page.click("#btn-configure")
        page.wait_for_timeout(300)
        page.click("#btn-alarm")
        page.wait_for_timeout(500)
        check(page.inner_text("#status-badge") == "告警倒计时", "触发告警后进入告警倒计时")

        # Bulk-generate readings through the page's own origin/API so the
        # library is large enough for visible page-count reclamation.
        total = page.evaluate(
            """async (perPath) => {
              let n = 0;
              for (let i = 0; i < perPath; i++) {
                for (const [name, base] of [["collector_a", 20], ["collector_b", 60]]) {
                  const r = await fetch(`/api/push/${name}`, {
                    method: "POST", headers: {"Content-Type": "application/json"},
                    body: JSON.stringify({value: base + i * 0.1}),
                  });
                  const b = await r.json();
                  if (b.reading && b.reading.id) n += 1;
                }
              }
              return n;
            }""",
            PUSH_PER_PATH,
        )
        check(total == PUSH_PER_PATH * 2, f"网页上下文内两路共受理 {total} 笔读数")

        # Wait for all rows to commit.
        deadline = time.time() + 20
        committed_n = 0
        while time.time() < deadline:
            committed_n = page.evaluate(
                "async () => (await (await fetch('/api/readings')).json()).committed.length"
            )
            if committed_n >= PUSH_PER_PATH * 2:
                break
            page.wait_for_timeout(200)
        check(committed_n >= PUSH_PER_PATH * 2, f"两路读数已全部落库（{committed_n} 条）")

        # --- Stop, drain and close through the real buttons ---------------
        page.click('#card-collector_a .stop-btn')
        page.click('#card-collector_b .stop-btn')
        page.wait_for_function(
            "() => document.querySelector('#state-collector_a').textContent === '已停收' &&"
            " document.querySelector('#state-collector_b').textContent === '已停收'",
            timeout=15000,
        )
        check(page.is_enabled("#btn-close"), "两路停收后确认关库可用")
        page.click("#btn-close")
        page.wait_for_function(
            "() => document.querySelector('#status-badge').textContent === '已关库'",
            timeout=10000,
        )
        check(page.inner_text("#reclaim-badge") == "可整理", "关库后整理面板徽章变为「可整理」")
        page.wait_for_selector("#btn-reclaim-run:not([disabled])", timeout=10000)
        check(page.is_enabled("#btn-reclaim-run"), "「开始整理」按钮已启用")

        # --- Successful reclaim via the page form -------------------------
        page.fill("#keep-collector_a", "8")
        page.fill("#keep-collector_b", "6")
        page.fill("#temp-limit-mb", "64")
        page.click("#btn-reclaim-preview")
        page.wait_for_function(
            "() => document.querySelector('#reclaim-plan').innerText.includes('将删除')",
            timeout=8000,
        )
        plan_text = page.inner_text("#reclaim-plan")
        check("保留最后 8 笔" in plan_text and "保留最后 6 笔" in plan_text,
              "预览按两路填写笔数显示保留/删除计划")

        page.click("#btn-reclaim-run")
        page.wait_for_function(
            "() => document.querySelector('#reclaim-badge').textContent === '整理完成'",
            timeout=30000,
        )
        banner = page.inner_text("#reclaim-banner")
        check("整理完成" in banner and "回收" in banner, f"成功横幅含整理结果与回收量: {banner[:80]}")

        before_txt = page.inner_text("#db-before-bytes")
        after_txt = page.inner_text("#db-after-bytes")
        freed_txt = page.inner_text("#db-freed-bytes")
        check(before_txt != "--" and after_txt != "--", f"页面显示整理前后字节数: {before_txt} / {after_txt}")
        check(freed_txt.startswith("-") and freed_txt != "--", f"页面显示实际回收字节: {freed_txt}")

        status = page.evaluate("async () => (await (await fetch('/api/reclaim/status')).json()).op")
        check(status["status"] == "succeeded" and
              status["after_bytes"] < status["before_bytes"],
              f"接口核对库文件收缩 {status['before_bytes']} -> {status['after_bytes']}")
        check(status["rows_after"] == 14, f"整理后库内 14 条（实际 {status['rows_after']}）")

        # Ledger tags and retained deleted ids.
        page.wait_for_selector("#reclaim-ledger .ledger-chip.deleted", timeout=8000)
        ledger_text = page.inner_text("#reclaim-ledger")
        summary = page.inner_text("#ledger-summary")
        check("已删" in summary and "保留" in summary, f"台账统计显示保留/已删: {summary}")
        deleted_id = page.evaluate(
            """async () => {
              const op = (await (await fetch('/api/reclaim/status')).json()).op;
              const d = op.ledger.find(e => !e.kept);
              return d ? d.id : null;
            }""",
        )
        check(bool(deleted_id) and deleted_id in ledger_text,
              f"已删编号 {deleted_id} 仍带「已删」标记列在本轮台账中")
        in_card = page.evaluate(
            """(id) => {
              return [...document.querySelectorAll('.committed-list')]
                .some(el => el.textContent.includes(id));
            }""",
            deleted_id,
        )
        check(in_card, "已删编号仍出现在采集路卡片的本轮「已落库」清单中")

        # Details table reflects the complete post-reclaim library.
        page.click("#btn-refresh-details")
        page.wait_for_function(
            "() => document.querySelectorAll('#readings-tbody tr').length === 14",
            timeout=8000,
        )
        meta = page.inner_text("#details-meta")
        check("库内 14 条" in meta and "完整快照" in meta, f"明细查询展示整理后 14 条: {meta}")
        page.screenshot(path="/tmp/reclaim-success.png", full_page=True)

        # --- Temporary-space insufficiency through the page ---------------
        page.fill("#temp-limit-mb", "0.001")   # ~1 KiB, below one SQLite page
        page.fill("#keep-collector_a", "3")
        page.fill("#keep-collector_b", "3")
        page.click("#btn-reclaim-run")
        page.wait_for_function(
            "() => document.querySelector('#reclaim-badge').textContent === '整理失败'",
            timeout=30000,
        )
        fail_banner = page.inner_text("#reclaim-banner")
        check("临时空间不足" in fail_banner, f"页面显示临时空间不足失败横幅: {fail_banner[:100]}")
        check("清理" in fail_banner and "重试" in fail_banner, "失败横幅说明临时文件已清理且可重试")
        check(page.inner_text("#temp-bytes") in ("0 B",), "失败后临时文件合计显示 0 B")

        # Original library details remain queryable and unchanged (14 rows).
        page.click("#btn-refresh-details")
        page.wait_for_timeout(600)
        detail_count = page.eval_on_selector_all(
            "#readings-tbody tr", "els => els.length")
        check(detail_count == 14, f"空间不足失败后原库明细仍可查且为 14 条（实际 {detail_count}）")
        page.screenshot(path="/tmp/reclaim-temp-fail.png", full_page=True)

        # --- Retry with an adequate cap through the same form --------------
        page.fill("#temp-limit-mb", "64")
        page.click("#btn-reclaim-run")
        page.wait_for_function(
            "() => document.querySelector('#reclaim-badge').textContent === '整理完成'",
            timeout=30000,
        )
        page.click("#btn-refresh-details")
        page.wait_for_function(
            "() => document.querySelectorAll('#readings-tbody tr').length === 6",
            timeout=8000,
        )
        check("库内 6 条" in page.inner_text("#details-meta"), "调高上限重试后明细为 6 条（3+3）")
        retry_status = page.evaluate(
            "async () => (await (await fetch('/api/reclaim/status')).json()).op")
        check(retry_status["status"] == "succeeded" and retry_status["rows_after"] == 6,
              "重试整理成功且保留 3+3 笔")
        ledger_count = len(retry_status["ledger"])
        check(ledger_count >= PUSH_PER_PATH * 2,
              f"重试后台账仍保留本轮全部编号（{ledger_count}）")
        page.screenshot(path="/tmp/reclaim-retry.png", full_page=True)

        check(not errors, f"无前端 JS / 控制台错误 ({errors[:5]})")
        browser.close()

    print("\nSCREENSHOTS: /tmp/reclaim-success.png /tmp/reclaim-temp-fail.png /tmp/reclaim-retry.png")
    print("RESULT:", "ALL CHECKS PASSED" if not failures else f"FAILED: {failures}")
    return 0 if not failures else 1


if __name__ == "__main__":
    sys.exit(main())
