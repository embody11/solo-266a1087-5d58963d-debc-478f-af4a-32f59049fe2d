"""Flask operator page for the UPS low-battery shutdown drill."""

from __future__ import annotations

import os
import threading

from flask import Flask, jsonify, render_template, request

import drill
import reclaim

app = Flask(__name__)

DATA_DIR = os.environ.get("DATA_DIR", os.path.join(os.path.dirname(__file__), "data"))
DB_PATH = os.path.join(DATA_DIR, "readings.db")

_lock = threading.RLock()
_drill = None
_generation = 0
_reclaim = None


def _db_path_for(generation: int) -> str:
    # A fresh reset uses a new file so nothing from the prior run leaks in.
    if generation == 0:
        return DB_PATH
    return os.path.join(DATA_DIR, f"readings-{generation}.db")

COLLECTORS = ("collector_a", "collector_b")
LABELS = {"collector_a": "采集路 A", "collector_b": "采集路 B"}
DEFAULT_DELAYS_MS = {"collector_a": 800, "collector_b": 800}
DEFAULT_COUNTDOWN_S = 15.0
DEFAULT_CLOSE_RESERVE_S = 5.0


def get_drill() -> drill.Drill:
    global _drill
    with _lock:
        if _drill is None:
            os.makedirs(DATA_DIR, exist_ok=True)
            # Clean up reclaim temp files orphaned by an earlier process.
            try:
                reclaim.sweep_stale_temp_files(DATA_DIR)
            except Exception:
                pass
            path = _db_path_for(_generation)
            for suffix in ("", "-wal", "-shm"):
                stale = path + suffix
                if os.path.exists(stale):
                    try:
                        os.remove(stale)
                    except OSError:
                        pass
            worker = drill.IngestWorker(path)
            collectors = {
                name: drill.Collector(name, delay_ms=DEFAULT_DELAYS_MS[name])
                for name in COLLECTORS
            }
            for c in collectors.values():
                c.bind(worker)
            d = drill.Drill(worker, collectors)
            d.configure(DEFAULT_COUNTDOWN_S, DEFAULT_CLOSE_RESERVE_S,
                        dict(DEFAULT_DELAYS_MS))
            _drill = d
        return _drill


def reset_drill() -> drill.Drill:
    """Discard the current drill and start a clean one (test convenience)."""
    global _drill, _generation
    with _lock:
        old = _drill
        _drill = None
        _generation += 1
    if old is not None:
        try:
            old.worker.close()
        except Exception:
            pass
    return get_drill()


def get_reclaim() -> "reclaim.ReclaimManager":
    """Singleton post-close library reclamation manager."""
    global _reclaim
    if _reclaim is None:
        with _lock:
            if _reclaim is None:
                # The provider is invoked by request/worker threads later and
                # always resolves the current generation's database path.
                _reclaim = reclaim.ReclaimManager(
                    path_provider=lambda: get_drill().worker.db_path,
                    collectors=COLLECTORS,
                )
    return _reclaim


@app.route("/")
def index():
    return render_template(
        "index.html",
        labels=LABELS,
        collectors=COLLECTORS,
        default_delays=DEFAULT_DELAYS_MS,
        default_countdown=DEFAULT_COUNTDOWN_S,
        default_reserve=DEFAULT_CLOSE_RESERVE_S,
    )


@app.get("/api/state")
def api_state():
    return jsonify(get_drill().snapshot())


@app.post("/api/configure")
def api_configure():
    payload = request.get_json(silent=True) or {}
    delays = {}
    for name in COLLECTORS:
        raw = payload.get("delays", {}).get(name, DEFAULT_DELAYS_MS[name])
        try:
            delays[name] = int(raw)
        except (TypeError, ValueError):
            return jsonify({"error": f"{LABELS[name]} 的写入延时不是整数"}), 400
    try:
        countdown = float(payload.get("countdown_s", DEFAULT_COUNTDOWN_S))
        reserve = float(payload.get("close_reserve_s", DEFAULT_CLOSE_RESERVE_S))
    except (TypeError, ValueError):
        return jsonify({"error": "倒计时或关库预留时长格式不正确"}), 400
    try:
        get_drill().configure(countdown, reserve, delays)
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400
    return jsonify(get_drill().snapshot())


@app.post("/api/alarm")
def api_alarm():
    try:
        get_drill().trigger_alarm()
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 409
    return jsonify(get_drill().snapshot())


@app.post("/api/stop/<name>")
def api_stop(name: str):
    if name not in COLLECTORS:
        return jsonify({"error": f"未知采集路: {name}"}), 404
    try:
        get_drill().stop_collector(name)
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 409
    return jsonify(get_drill().snapshot())


@app.post("/api/push/<name>")
def api_push(name: str):
    if name not in COLLECTORS:
        return jsonify({"error": f"未知采集路: {name}"}), 404
    payload = request.get_json(silent=True) or {}
    raw = payload.get("value")
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return jsonify({"error": "读数必须是数字"}), 400
    result = get_drill().collectors[name].push_reading(value)
    return jsonify({
        "reading": result,
        "state": get_drill().snapshot(),
    })


@app.post("/api/close")
def api_close():
    try:
        snap = get_drill().close_or_fail()
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 409
    return jsonify(snap)


@app.post("/api/fail-fast")
def api_fail_fast():
    """Test/ops hook: time's up without an orderly close -> 停机失败."""
    d = get_drill()
    with d._lock:
        if d.state in (drill.IDLE, drill.CLOSED, drill.FAILED):
            return jsonify({"error": "当前状态不能判停机失败"}), 409
        d.state = drill.FAILED
        if not d.failure_reason:
            d.failure_reason = "断电时刻已到，数据库仍未关闭"
    return jsonify(d.snapshot())


@app.post("/api/cancel/<name>")
def api_cancel(name: str):
    if name not in COLLECTORS:
        return jsonify({"error": f"未知采集路: {name}"}), 404
    d = get_drill()
    if d.state in (drill.CLOSED, drill.FAILED, drill.IDLE):
        return jsonify({"error": "当前状态不能取消写入"}), 409
    cancelled = d.collectors[name].cancel_uncommitted()
    return jsonify({
        "cancelled": cancelled,
        "state": d.snapshot(),
    })


@app.post("/api/reset")
def api_reset():
    manager = get_reclaim()
    if manager.is_running():
        return jsonify({
            "error": "本轮库整理正在进行，请等待整理结束（成功或失败）后再重置演练",
            "code": "reclaim_running",
        }), 409
    snap = reset_drill().snapshot()
    manager.reset()
    return jsonify(snap)


@app.get("/api/readings")
def api_readings():
    d = get_drill()
    return jsonify({
        "committed": d.committed_rows(),
        "snapshot": d.snapshot(),
    })


# -- post-close SQLite library reclamation ---------------------------------

def _parse_keep(payload: dict) -> dict:
    """Accept several natural key shapes.

    Supported: top-level ``keep_a/keep_b``; a ``keep`` block keyed by full
    collector name (``collector_a``) or short path letter (``a``/``b``).
    A missing/None/empty value means "keep every current row of that path".
    """
    keep_block = payload.get("keep") if isinstance(payload.get("keep"), dict) else {}
    keep = {}
    for name in COLLECTORS:
        short = name.rsplit("_", 1)[-1]          # "a" / "b"
        raw = None
        if f"keep_{short}" in payload:
            raw = payload.get(f"keep_{short}")
        elif name in keep_block:
            raw = keep_block[name]
        elif short in keep_block:
            raw = keep_block[short]
        if raw is None or raw == "":
            keep[name] = None
            continue
        try:
            n = int(raw)
        except (TypeError, ValueError):
            raise ValueError(f"{LABELS[name]} 的保留笔数必须是整数")
        if n < 0:
            raise ValueError(f"{LABELS[name]} 的保留笔数不能为负数")
        keep[name] = n
    return keep


def _parse_temp_limit(payload: dict):
    if payload.get("temp_limit_bytes") is not None:
        try:
            limit = int(payload["temp_limit_bytes"])
        except (TypeError, ValueError):
            raise ValueError("临时空间上限（字节）必须是整数")
        if limit < 0:
            raise ValueError("临时空间上限不能为负数")
        return limit
    if payload.get("temp_limit_mb") is not None:
        try:
            mb = float(payload["temp_limit_mb"])
        except (TypeError, ValueError):
            raise ValueError("临时空间上限（MB）必须是数字")
        if mb < 0:
            raise ValueError("临时空间上限不能为负数")
        return int(round(mb * 1024 * 1024))
    if payload.get("temp_limit") is not None:
        # Generic alias, interpreted as bytes.
        try:
            limit = int(payload["temp_limit"])
        except (TypeError, ValueError):
            raise ValueError("临时空间上限必须是整数（字节）")
        if limit < 0:
            raise ValueError("临时空间上限不能为负数")
        return limit
    return None


@app.get("/api/reclaim/status")
def api_reclaim_status():
    manager = get_reclaim()
    body = manager.status()
    try:
        drill_state = get_drill().state
    except Exception:  # pragma: no cover - defensive
        drill_state = None
    body["drill_state"] = drill_state
    body["enabled"] = drill_state == drill.CLOSED
    return jsonify(body)


@app.post("/api/reclaim/preview")
def api_reclaim_preview():
    payload = request.get_json(silent=True) or {}
    try:
        keep = _parse_keep(payload)
        plan = get_reclaim().preview(keep)
    except reclaim.ReclaimValidationError as exc:
        return jsonify({"error": str(exc), "code": exc.code}), 400
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400
    return jsonify(plan)


@app.post("/api/reclaim/run")
def api_reclaim_run():
    d = get_drill()
    if d.state != drill.CLOSED:
        return jsonify({
            "error": "只有值班员正常关库（状态为“已关库”）后，才能整理本轮 SQLite 库",
            "code": "not_closed",
        }), 409
    payload = request.get_json(silent=True) or {}
    try:
        keep = _parse_keep(payload)
        limit = _parse_temp_limit(payload)
        get_reclaim().start(keep, limit)
    except reclaim.ReclaimBusy as exc:
        return jsonify({"error": str(exc), "code": exc.code}), 409
    except reclaim.ReclaimValidationError as exc:
        return jsonify({"error": str(exc), "code": exc.code}), 400
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400
    return jsonify(get_reclaim().status())


@app.get("/api/health")
def api_health():
    return jsonify({"ok": True})


if __name__ == "__main__":
    port = int(os.environ.get("PORT", "8080"))
    app.run(host="0.0.0.0", port=port, debug=False, threaded=True)
