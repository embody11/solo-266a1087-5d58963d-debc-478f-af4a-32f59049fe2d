/* UPS 停机演练操作页前端 */
(() => {
  const COLLECTORS = ["collector_a", "collector_b"];
  const LABELS = { collector_a: "采集路 A", collector_b: "采集路 B" };
  const DRILL_LABELS = {
    idle: "待命",
    alarmed: "告警倒计时",
    shutting: "停收排空中",
    reserved: "关库锁定",
    closed: "已关库",
    failed: "停机失败",
  };
  const COLLECTOR_LABELS = {
    idle: "待告警",
    collecting: "采集中",
    draining: "排空中",
    stopped: "已停收",
  };

  const el = (id) => document.getElementById(id);
  const logEl = el("log");
  let lastDrillState = "idle";
  let lastFailure = null;
  let pollTimer = null;

  function log(message, cls = "") {
    const line = document.createElement("div");
    if (cls) line.className = cls;
    const stamp = new Date().toLocaleTimeString("zh-CN", { hour12: false });
    line.textContent = `[${stamp}] ${message}`;
    logEl.appendChild(line);
    while (logEl.childElementCount > 200) logEl.removeChild(logEl.firstChild);
    logEl.scrollTop = logEl.scrollHeight;
  }

  function fmtTime(value) {
    if (value === null || value === undefined) return "--";
    return new Date(value * 1000).toLocaleTimeString("zh-CN", {
      hour12: false,
      hour: "2-digit",
      minute: "2-digit",
      second: "2-digit",
    }) + "." + String(Math.floor(value * 1000) % 1000).padStart(3, "0");
  }

  async function api(path, options = {}) {
    const res = await fetch(path, {
      headers: { "Content-Type": "application/json" },
      ...options,
    });
    let body = null;
    try { body = await res.json(); } catch (_) { body = null; }
    if (!res.ok) {
      throw new Error((body && body.error) || `请求失败 (${res.status})`);
    }
    return body;
  }

  function setList(card, listSel, countSel, ids) {
    const list = card.querySelector(listSel);
    card.querySelector(countSel).textContent = ids.length;
    if (ids.length) {
      list.textContent = ids.join("\n");
      list.classList.remove("empty");
    } else {
      list.textContent = "暂无";
      list.classList.add("empty");
    }
  }

  function render(snap) {
    if (!snap) return;
    const state = snap.state;
    const remaining = snap.remaining_s ?? 0;

    // Global status
    const badge = el("status-badge");
    badge.textContent = DRILL_LABELS[state] || state;
    badge.className = `badge ${state}`;
    let detail = "尚未触发告警";
    if (state === "alarmed") detail = `倒计时 ${remaining.toFixed(2)}s`;
    else if (state === "shutting") detail = "等待两路排空并确认在途写入";
    else if (state === "reserved") detail = "已锁定关库窗口，正在关库";
    else if (state === "closed") detail = "数据库已安全关闭";
    else if (state === "failed") detail = `停机失败：${snap.failure_reason || ""}`;
    el("status-detail").textContent = detail;

    // Timeline
    el("alarm-at").textContent = fmtTime(snap.alarm_at);
    el("deadline-at").textContent = fmtTime(snap.deadline_at);
    el("stop-at").textContent = fmtTime(snap.stop_requested_at);
    el("reserve-at").textContent = fmtTime(snap.reserved_at);
    el("closed-at").textContent = fmtTime(snap.closed_at);

    el("countdown-label").textContent =
      state === "closed" ? "已关库，剩余" :
      state === "failed" ? "已断电，剩余" : "距离断电";
    el("countdown-value").textContent =
      state === "idle" ? "--" : `${(remaining ?? 0).toFixed(2)}s`;

    const total = snap.countdown_s || 1;
    const pct = Math.max(0, Math.min(100, ((remaining ?? total) / total) * 100));
    const fill = el("progress-fill");
    fill.style.width = `${pct}%`;
    fill.style.background =
      state === "closed" ? "#3fb950" :
      state === "failed" ? "#f85149" :
      remaining <= snap.close_reserve_s ? "#f85149" :
      remaining <= snap.close_reserve_s * 2 ? "#d29922" : "#388bfd";

    const banner = el("close-banner");
    banner.className = "banner hidden";
    if (state === "closed") {
      banner.textContent = "停机成功：两路已停收并排空，在途写入均已确认提交或取消，数据库已关闭。";
      banner.classList.add("success");
      banner.classList.remove("hidden");
    } else if (state === "failed") {
      banner.textContent = `停机失败：${snap.failure_reason || "未能在断电前完成关库"}`;
      banner.classList.add("failure");
      banner.classList.remove("hidden");
    } else if (state === "reserved") {
      banner.textContent = "已进入关库预留窗口，正在关闭数据库。";
      banner.classList.add("info");
      banner.classList.remove("hidden");
    }

    // Global buttons
    const idle = state === "idle";
    el("btn-alarm").disabled = !idle;
    el("btn-configure").disabled = !idle;
    el("btn-close").disabled = !(
      snap.both_stopped && state !== "closed" && state !== "failed"
    );

    // Per-collector cards
    for (const name of COLLECTORS) {
      const card = el(`card-${name}`);
      const info = snap.collectors.find((c) => c.name === name);
      const stateEl = el(`state-${name}`);
      stateEl.textContent = COLLECTOR_LABELS[info.state] || info.state;
      stateEl.className = `badge ${info.state}`;

      card.querySelector(".stop-time").textContent = fmtTime(info.stopped_at);
      card.querySelector(".drain-time").textContent = fmtTime(info.drain_confirmed_at);
      card.querySelector(".delay-time").textContent = `${info.delay_ms} ms`;

      card.querySelector(".stop-btn").disabled = info.state !== "collecting";
      // 试送 stays clickable for the whole drill: after a path stops the
      // page must be able to show that the reading is refused.
      card.querySelector(".push-btn").disabled =
        state === "closed" || state === "failed" || state === "idle";
      card.querySelector(".cancel-btn").disabled = info.in_flight.length === 0;

      setList(card, ".committed-list", ".committed-count", info.committed);
      setList(card, ".resend-list", ".resend-count", info.needs_resend);
      setList(card, ".inflight-list", ".inflight-count", info.in_flight);
      setList(card, ".cancelled-list", ".cancelled-count", info.cancelled);
    }

    const committed = snap.collectors.reduce((n, c) => n + c.committed.length, 0);
    const resend = snap.collectors.reduce((n, c) => n + c.needs_resend.length, 0);
    el("sqlite-count").textContent =
      `SQLite 已落库 ${committed} 条（本轮台账，整理删除的编号仍保留）· 需补传 ${resend} 条`;

    // State-change log (once per transition)
    if (state !== lastDrillState) {
      log(`演练状态：${DRILL_LABELS[lastDrillState] || lastDrillState} → ${DRILL_LABELS[state] || state}`,
        state === "failed" ? "alert" : state === "closed" ? "ok" : "");
      lastDrillState = state;
    }
    if (state === "failed" && snap.failure_reason !== lastFailure) {
      log(`停机失败：${snap.failure_reason}`, "alert");
      lastFailure = snap.failure_reason;
    }
  }

  async function refresh() {
    try {
      render(await api("/api/state"));
    } catch (err) {
      log(`刷新状态失败：${err.message}`, "alert");
    }
  }

  async function doConfigure() {
    const payload = {
      countdown_s: Number(el("countdown").value),
      close_reserve_s: Number(el("reserve").value),
      delays: {},
    };
    for (const name of COLLECTORS) {
      payload.delays[name] = Number(el(`delay-${name}`).value);
    }
    try {
      const snap = await api("/api/configure", {
        method: "POST", body: JSON.stringify(payload),
      });
      render(snap);
      const delays = snap.collectors.map((c) => c.delay_ms + "ms").join(" / ");
      log(`参数已应用：倒计时 ${snap.countdown_s}s，关库预留 ` +
        `${snap.close_reserve_s}s，写入延时 ${delays}`, "ok");
    } catch (err) {
      log(`参数无效：${err.message}`, "alert");
    }
  }

  async function doAlarm() {
    try {
      render(await api("/api/alarm", { method: "POST" }));
      log("已触发 UPS 低电量告警：两路开始采集，断电倒计时启动。", "warn");
    } catch (err) {
      log(`触发告警失败：${err.message}`, "alert");
    }
  }

  async function doStop(name) {
    try {
      const snap = await api(`/api/stop/${name}`, { method: "POST" });
      render(snap);
      const info = snap.collectors.find((c) => c.name === name);
      log(`${LABELS[name]} 已停收，进入排空：此后拒收新读数。` +
        (info.drain_confirmed_at ? " 排空已确认。" : " 等待在途写入提交或取消。"), "warn");
    } catch (err) {
      log(`停收 ${LABELS[name]} 失败：${err.message}`, "alert");
    }
  }

  async function doPush(name) {
    const input = el(`card-${name}`).querySelector(".push-value");
    const value = Number(input.value);
    try {
      const res = await api(`/api/push/${name}`, {
        method: "POST", body: JSON.stringify({ value }),
      });
      render(res.state);
      if (res.reading.status === "rejected") {
        log(`${LABELS[name]} 已停收，拒收新读数（试送被拒）。`, "alert");
      } else if (res.reading.status === "committed") {
        log(`试送读数 ${res.reading.id} = ${value} 已落库。`, "ok");
      } else {
        log(`试送读数 ${res.reading.id} = ${value} 已受理，等待写入确认。`);
      }
    } catch (err) {
      log(`试送失败：${err.message}`, "alert");
    }
  }

  async function doCancel(name) {
    try {
      const res = await api(`/api/cancel/${name}`, { method: "POST" });
      render(res.state);
      if (res.cancelled.length) {
        log(`${LABELS[name]} 已取消写入：${res.cancelled.join("、")}；不会落库，需补传。`, "warn");
      } else {
        log(`${LABELS[name]} 没有可取消的在途写入。`, "warn");
      }
    } catch (err) {
      log(`取消写入失败：${err.message}`, "alert");
    }
  }

  async function doClose() {
    try {
      const snap = await api("/api/close", { method: "POST" });
      render(snap);
      if (snap.state === "closed") log("关库成功。", "ok");
      else if (snap.state === "failed") log(`关库失败：${snap.failure_reason}`, "alert");
    } catch (err) {
      log(`关库失败：${err.message}`, "alert");
    }
  }

  async function doReset() {
    try {
      const snap = await api("/api/reset", { method: "POST" });
      render(snap);
      // Reset starts a fresh drill with default parameters; reload so the
      // form inputs show those defaults instead of the stale values.
      window.location.reload();
    } catch (err) {
      log(`重置失败：${err.message}`, "alert");
    }
  }

  // -- post-close SQLite reclamation -------------------------------------
  const reclaimState = { running: false, ledgerSig: "", loggedKey: null };

  function formatBytes(n) {
    if (n === null || n === undefined) return "--";
    if (n < 1024) return `${n} B`;
    const units = ["KiB", "MiB", "GiB"];
    let v = n / 1024;
    let i = 0;
    while (v >= 1024 && i < units.length - 1) { v /= 1024; i += 1; }
    return `${v.toFixed(v >= 10 ? 1 : 2)} ${units[i]}`;
  }

  function escHtml(s) {
    return String(s).replace(/[&<>"']/g, (ch) => ({
      "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;",
    }[ch]));
  }

  function reclaimPayload() {
    const payload = {};
    for (const name of COLLECTORS) {
      const short = name.rsplit("_", 1)[-1];
      const raw = el(`keep-${name}`).value.trim();
      payload[`keep_${short}`] = raw === "" ? null : Number(raw);
    }
    const mbRaw = el("temp-limit-mb").value.trim();
    payload.temp_limit_mb = mbRaw === "" ? null : Number(mbRaw);
    return payload;
  }

  function renderReclaim(body) {
    if (!body) return;
    const ready = !!body.enabled;
    const running = !!body.running;
    reclaimState.running = running;
    const op = body.op || null;
    const opStatus = op ? op.status : body.status;

    // Badge
    const badge = el("reclaim-badge");
    if (!ready) {
      badge.textContent = "未关库";
      badge.className = "badge idle";
    } else if (running) {
      badge.textContent = "整理中";
      badge.className = "badge reserved";
    } else if (opStatus === "succeeded") {
      badge.textContent = "整理完成";
      badge.className = "badge closed";
    } else if (opStatus === "failed") {
      badge.textContent = "整理失败";
      badge.className = "badge failed";
    } else {
      badge.textContent = "可整理";
      badge.className = "badge stopped";
    }

    // Inputs / buttons
    for (const id of ["keep-collector_a", "keep-collector_b", "temp-limit-mb",
      "btn-reclaim-preview", "btn-reclaim-run"]) {
      el(id).disabled = !ready || running;
    }
    el("btn-reclaim-run").textContent = running ? "整理中…" : "开始整理并回收空页";

    // Placeholders reflect the live library counts.
    for (const name of COLLECTORS) {
      const n = body.db_counts ? body.db_counts[name] : null;
      el(`keep-${name}`).placeholder = n === null ? "留空 = 全部保留" : `库内现有 ${n} 笔；留空 = 全部保留`;
    }

    // Byte stats
    el("db-before-bytes").textContent = op && op.before_bytes != null ? formatBytes(op.before_bytes) : "--";
    el("db-after-bytes").textContent = op && op.after_bytes != null ? formatBytes(op.after_bytes) : "--";
    el("db-freed-bytes").textContent = op && op.freed_bytes != null ? `-${formatBytes(op.freed_bytes)}` : "--";
    el("temp-bytes").textContent = op ? formatBytes(op.temp_bytes) : "0 B";
    const limitText = op && op.temp_limit_bytes != null
      ? formatBytes(op.temp_limit_bytes)
      : `${Number(el("temp-limit-mb").value || 0).toFixed(1)} MB`;
    el("temp-limit-text").textContent = limitText;

    // Banner
    const banner = el("reclaim-banner");
    banner.className = "banner hidden";
    banner.textContent = "";
    if (running && op) {
      banner.classList.add("info");
      banner.classList.remove("hidden");
      banner.textContent = `正在重建紧凑库文件：本次临时文件合计 ${formatBytes(op.temp_bytes)}` +
        (op.temp_limit_bytes != null ? ` / 上限 ${formatBytes(op.temp_limit_bytes)}` : "") +
        "；期间可随时查询明细，每次都是完整快照。";
    } else if (opStatus === "succeeded" && op) {
      const parts = COLLECTORS.map((n) =>
        `${LABELS[n]} 保留 ${op.keep_effective[n] ?? 0}、删除 ${op.deleted_counts[n] ?? 0}`);
      banner.classList.add("success");
      banner.classList.remove("hidden");
      banner.textContent = `整理完成：${parts.join("；")}。库文件 ${formatBytes(op.before_bytes)} → ` +
        `${formatBytes(op.after_bytes)}，回收 ${formatBytes(op.freed_bytes)}。已删编号仍保留在下方台账中。`;
    } else if (opStatus === "failed" && op) {
      banner.classList.add("failure");
      banner.classList.remove("hidden");
      const head = op.error_code === "temp_limit"
        ? "临时空间不足，整理已中止。"
        : "写盘失败，整理已中止。";
      banner.textContent = `${head} ${op.error || ""} 本次临时文件已清理，原库明细仍可查询；调整上限或保留笔数后可重试。`;
    }

    // Transition logging + refresh details once a run settles.
    const key = op ? `${op.op_id}:${op.status}` : "idle";
    if (key !== reclaimState.loggedKey) {
      if (op && op.status === "running") {
        log(`开始整理本轮库：A 保留 ${op.keep_requested.collector_a == null ? "全部" : op.keep_requested.collector_a} / ` +
          `B 保留 ${op.keep_requested.collector_b == null ? "全部" : op.keep_requested.collector_b}，` +
          `临时上限 ${op.temp_limit_bytes == null ? "未设置" : formatBytes(op.temp_limit_bytes)}。`, "warn");
      } else if (op && op.status === "succeeded") {
        log(`库整理成功：${formatBytes(op.before_bytes)} → ${formatBytes(op.after_bytes)}，` +
          `回收 ${formatBytes(op.freed_bytes)}；删除编号已记入本轮台账。`, "ok");
        loadReadings();
      } else if (op && op.status === "failed") {
        log(`库整理失败（${op.error_code}）：${op.error || ""} 临时文件已清理，原库可查、可重试。`, "alert");
        loadReadings();
      }
      reclaimState.loggedKey = key;
    }

    renderLedger(op);
  }

  function renderLedger(op) {
    const box = el("reclaim-ledger");
    const ledger = op && Array.isArray(op.ledger) ? op.ledger : [];
    const deleted = ledger.filter((e) => !e.kept).length;
    const sig = `${op ? op.op_id : "none"}:${op ? op.status : "-"}:${ledger.length}:${deleted}`;
    if (sig === reclaimState.ledgerSig) return;
    reclaimState.ledgerSig = sig;
    if (!ledger.length) {
      box.textContent = "完成一次整理后，这里按提交顺序列出本轮全部读数编号，并标注「保留」或「已删」。";
      box.classList.add("empty");
      el("ledger-summary").textContent = "";
      return;
    }
    box.classList.remove("empty");
    box.textContent = "";
    let keptN = 0;
    for (const name of COLLECTORS) {
      const entries = ledger.filter((e) => e.collector === name);
      if (!entries.length) continue;
      const group = document.createElement("div");
      group.className = "ledger-group";
      const h = document.createElement("h4");
      const k = entries.filter((e) => e.kept).length;
      keptN += k;
      h.textContent = `${LABELS[name]}（共 ${entries.length}，保留 ${k}，已删 ${entries.length - k}）`;
      group.appendChild(h);
      const chips = document.createElement("div");
      chips.className = "ledger-chips";
      for (const e of entries) {
        const chip = document.createElement("span");
        chip.className = `ledger-chip ${e.kept ? "kept" : "deleted"}`;
        chip.title = `提交顺序 #${e.commit_seq} · ${e.kept ? "整理后保留" : "已删除（编号仍记在本轮清单）"}`;
        chip.textContent = e.id;
        const tag = document.createElement("em");
        tag.className = "chip-tag";
        tag.textContent = e.kept ? "保留" : "已删";
        chip.appendChild(tag);
        chips.appendChild(chip);
      }
      group.appendChild(chips);
      box.appendChild(group);
    }
    // Any unknown collector rows (defensive).
    const known = new Set(COLLECTORS);
    const others = ledger.filter((e) => !known.has(e.collector));
    if (others.length) {
      const group = document.createElement("div");
      group.className = "ledger-group";
      const h = document.createElement("h4");
      h.textContent = `其他采集路（${others.length}）`;
      group.appendChild(h);
      const chips = document.createElement("div");
      chips.className = "ledger-chips";
      for (const e of others) {
        const chip = document.createElement("span");
        chip.className = `ledger-chip ${e.kept ? "kept" : "deleted"}`;
        chip.textContent = e.id;
        chips.appendChild(chip);
      }
      group.appendChild(chips);
      box.appendChild(group);
    }
    el("ledger-summary").textContent =
      `本轮台账共 ${ledger.length} 个编号 · 保留 ${keptN} · 已删 ${ledger.length - keptN}`;
  }

  async function refreshReclaim() {
    try {
      renderReclaim(await api("/api/reclaim/status"));
    } catch (err) {
      // The 500 ms poll must not spam the log; surface only via console.
      console.warn("reclaim status failed", err);
    }
  }

  async function doReclaimPreview() {
    try {
      const plan = await api("/api/reclaim/preview", {
        method: "POST", body: JSON.stringify(reclaimPayload()),
      });
      const box = el("reclaim-plan");
      box.innerHTML = "";
      for (const name of COLLECTORS) {
        const p = plan.collectors[name];
        const row = document.createElement("div");
        row.className = "plan-row";
        const head = document.createElement("div");
        head.className = "plan-head";
        head.innerHTML =
          `${escHtml(LABELS[name])}：库内 <b>${p.total}</b> 笔 → 按提交顺序保留最后 ` +
          `<b>${p.keep}</b> 笔，删除 <b class="del-n">${p.delete}</b> 笔` +
          (p.requested !== null && p.requested !== p.keep
            ? `（填写 ${p.requested} 笔，超过现有数量，按 ${p.keep} 笔计）` : "");
        row.appendChild(head);
        if (p.delete_ids.length) {
          const details = document.createElement("details");
          const summary = document.createElement("summary");
          summary.textContent = `将删除的编号（${p.delete_ids.length}）`;
          const list = document.createElement("div");
          list.className = "id-list resend-list mono plan-id-list";
          list.textContent = p.delete_ids.join("\n");
          details.appendChild(summary);
          details.appendChild(list);
          row.appendChild(details);
        }
        if (p.keep_ids.length) {
          const details = document.createElement("details");
          const summary = document.createElement("summary");
          summary.textContent = `将保留的最后几笔（${p.keep_ids.length}）`;
          const list = document.createElement("div");
          list.className = "id-list committed-list mono plan-id-list";
          list.textContent = p.keep_ids.join("\n");
          details.appendChild(summary);
          details.appendChild(list);
          row.appendChild(details);
        }
        box.appendChild(row);
      }
      log(`预览完成：共 ${plan.rows_total} 笔，A 保留 ${plan.collectors.collector_a.keep} / ` +
        `B 保留 ${plan.collectors.collector_b.keep}；确认后点「开始整理」。`, "warn");
    } catch (err) {
      log(`预览整理计划失败：${err.message}`, "alert");
    }
  }

  async function doReclaimRun() {
    try {
      const body = await api("/api/reclaim/run", {
        method: "POST", body: JSON.stringify(reclaimPayload()),
      });
      renderReclaim(body);
      log("整理请求已受理，后台重建库文件。", "warn");
    } catch (err) {
      log(`启动整理失败：${err.message}`, "alert");
    }
  }

  let detailsLoading = false;
  async function loadReadings() {
    if (detailsLoading) return;
    detailsLoading = true;
    const tbody = el("readings-tbody");
    try {
      const res = await api("/api/readings");
      const rows = res.committed || [];
      tbody.textContent = "";
      if (!rows.length) {
        const tr = document.createElement("tr");
        const td = document.createElement("td");
        td.colSpan = 4;
        td.className = "muted";
        td.textContent = "当前库内没有读数明细（已删编号仍可在上方台账中查到）";
        tr.appendChild(td);
        tbody.appendChild(tr);
      } else {
        for (const r of rows) {
          const tr = document.createElement("tr");
          const cells = [
            r.reading_id,
            LABELS[r.collector] || r.collector,
            Number(r.value).toFixed(2),
            fmtTime(r.committed_at),
          ];
          cells.forEach((text, idx) => {
            const td = document.createElement("td");
            td.textContent = text;
            if (idx === 0 || idx === 3) td.className = "mono";
            tr.appendChild(td);
          });
          tbody.appendChild(tr);
        }
      }
      const stamp = new Date().toLocaleTimeString("zh-CN", { hour12: false });
      el("details-meta").textContent = `库内 ${rows.length} 条 · 查询于 ${stamp} · 完整快照`;
    } catch (err) {
      el("details-meta").textContent = `查询失败：${err.message}`;
    } finally {
      detailsLoading = false;
    }
  }

  function bind() {
    el("btn-configure").addEventListener("click", doConfigure);
    el("btn-alarm").addEventListener("click", doAlarm);
    el("btn-close").addEventListener("click", doClose);
    el("btn-reset").addEventListener("click", doReset);
    for (const name of COLLECTORS) {
      const card = el(`card-${name}`);
      card.querySelector(".stop-btn").addEventListener("click", () => doStop(name));
      card.querySelector(".push-btn").addEventListener("click", () => doPush(name));
      card.querySelector(".cancel-btn").addEventListener("click", () => doCancel(name));
    }
    el("btn-reclaim-preview").addEventListener("click", doReclaimPreview);
    el("btn-reclaim-run").addEventListener("click", doReclaimRun);
    el("btn-refresh-details").addEventListener("click", loadReadings);
  }

  bind();
  refresh();
  refreshReclaim();
  loadReadings();
  pollTimer = setInterval(() => {
    refresh();
    refreshReclaim();
    if (reclaimState.running) loadReadings();
  }, 500);
})();
