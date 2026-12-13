"""Flask backend server for the VinUni PV-BESS EVCS Digital Twin Web App.

Supports both 31-day calibrated closed-loop replay and real-time Edge Gateway
telemetry ingestion (`POST /api/telemetry/ingest`) with SQLite ring-buffer
persistence and Server-Sent Events (`GET /api/live/stream`).
"""

from __future__ import annotations

import datetime as dt
import json
import os
import sqlite3
import sys
import threading
import time
from typing import Any, Dict, List, Optional

import numpy as np
from flask import Flask, Response, jsonify, request, send_from_directory, stream_with_context

_HERE = os.path.dirname(os.path.abspath(__file__))
_ROOT = os.path.dirname(_HERE)
for _p in (_HERE, _ROOT):
    if _p not in sys.path:
        sys.path.insert(0, _p)

try:
    from vinuni_dt_web.config import CFG, config_to_dict
    from vinuni_dt_web.ems_controller import simulate_day_closed_loop, solve_realtime_mpc_step
    from vinuni_dt_web.forecasters import (
        downsample_1m_to_15m,
        forecast_ev_day_ahead,
        forecast_pv_day_ahead,
    )
    from vinuni_dt_web.telemetry_sim import (
        analyze_telemetry_anomalies,
        clearsky_profile_15m,
        generate_month_telemetry,
    )
except ImportError:
    from config import CFG, config_to_dict
    from ems_controller import simulate_day_closed_loop, solve_realtime_mpc_step
    from forecasters import (
        downsample_1m_to_15m,
        forecast_ev_day_ahead,
        forecast_pv_day_ahead,
    )
    from telemetry_sim import (
        analyze_telemetry_anomalies,
        clearsky_profile_15m,
        generate_month_telemetry,
    )

app = Flask(__name__, static_folder=os.path.join(_HERE, "static"), static_url_path="/static")

_CACHE_PATH = os.path.join(_HERE, "cache", "month_results.json")
_LIVE_DB_PATH = os.environ.get("VINUNI_LIVE_DB", os.path.join(_HERE, "cache", "live_telemetry.db"))
_MAX_LIVE_ROWS = 240

_CACHE_LOCK = threading.Lock()
_LIVE_LOCK = threading.Lock()
_LIVE_COND = threading.Condition(_LIVE_LOCK)
_LIVE_SEQ = 0
_MONTH_CACHE: Dict[str, Any] = {}
_TELEMETRY_CACHE: Dict[str, Any] = {}
_SUPERVISORY_LOG: List[Dict[str, Any]] = []


def _ensure_live_db() -> sqlite3.Connection:
    os.makedirs(os.path.dirname(_LIVE_DB_PATH), exist_ok=True)
    conn = sqlite3.connect(_LIVE_DB_PATH, check_same_thread=False)
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS live_packets (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            received_epoch REAL NOT NULL,
            payload_json TEXT NOT NULL
        )
        """
    )
    conn.commit()
    return conn


_LIVE_DB_CONN: Optional[sqlite3.Connection] = None


def _get_live_db() -> sqlite3.Connection:
    global _LIVE_DB_CONN
    if _LIVE_DB_CONN is None:
        _LIVE_DB_CONN = _ensure_live_db()
    return _LIVE_DB_CONN


def _get_telemetry() -> Dict[str, Any]:
    with _CACHE_LOCK:
        if not _TELEMETRY_CACHE:
            _TELEMETRY_CACHE.update(generate_month_telemetry(CFG))
        return _TELEMETRY_CACHE


def _get_month_cache() -> Dict[str, Any]:
    with _CACHE_LOCK:
        if not _MONTH_CACHE:
            if not os.path.exists(_CACHE_PATH):
                raise FileNotFoundError(
                    f"Precomputed cache missing at {_CACHE_PATH}. Run precompute_cache.py first."
                )
            with open(_CACHE_PATH, "r", encoding="utf-8") as f:
                _MONTH_CACHE.update(json.load(f))
        return _MONTH_CACHE


def _ingest_live_packet(raw: Dict[str, Any]) -> Dict[str, Any]:
    """Validate, analyze, solve real-time MPC setpoints, and store a live telemetry packet."""
    global _LIVE_SEQ
    now_epoch = time.time()
    now_local = dt.datetime.now(dt.timezone(dt.timedelta(hours=7)))
    minute_of_day = int(raw.get("minute_of_day", now_local.hour * 60 + now_local.minute)) % 1440

    pv_kw = float(np.clip(float(raw.get("pv_kw", 0.0)), 0.0, CFG.pv_ac_limit_kw))

    # Per-charger array [AC-01, AC-02, AC-03, DC-01]
    if "ev_chargers_kw" in raw and isinstance(raw["ev_chargers_kw"], list) and len(raw["ev_chargers_kw"]) == 4:
        ev_arr = np.array([
            min(chg.max_kw, max(0.0, float(raw["ev_chargers_kw"][i])))
            for i, chg in enumerate(CFG.chargers)
        ], dtype=float)
    else:
        ev_total = max(0.0, float(raw.get("ev_kw", 0.0)))
        ev_arr = np.array([
            min(11.0, ev_total * 0.20),
            min(11.0, ev_total * 0.20),
            min(11.0, ev_total * 0.18),
            min(30.0, ev_total * 0.42),
        ], dtype=float)

    ev_total_kw = float(ev_arr.sum())
    bess_soc_kwh = float(np.clip(float(raw.get("bess_soc_kwh", CFG.e_init_kwh)), 0.0, CFG.bess_capacity_kwh))
    bess_kw = float(np.clip(float(raw.get("bess_kw", 0.0)), -CFG.bess_pack_nameplate_kw, CFG.bess_pack_nameplate_kw))
    grid_kw = float(np.clip(float(raw.get("grid_kw", max(0.0, ev_total_kw - pv_kw - bess_kw))), 0.0, CFG.grid_limit_kw))
    soc_raw_kwh = float(np.clip(float(raw.get("soc_raw_kwh", bess_soc_kwh)), 0.0, CFG.bess_capacity_kwh))
    aoi_in = raw.get("aoi_sec", 2.0)
    aoi_sec = max(0.0, float(aoi_in))

    # Estimate target reference E_ref from cached Proposed Day 7 curve at current minute_of_day
    cache = _get_month_cache()
    step15 = min(95, minute_of_day // 15)
    e_ref_target = float(cache["daily_logs"]["Proposed"][6]["series_15m"]["e_ref_kwh"][step15])

    mpc_out = solve_realtime_mpc_step(
        minute_of_day=minute_of_day,
        pv_now_kw=pv_kw,
        ev_chargers_now_kw=ev_arr,
        block_energies_kwh=(bess_soc_kwh / 2.0, bess_soc_kwh / 2.0),
        e_ref_target_kwh=e_ref_target,
        cfg=CFG,
    )
    rec_bess_kw = float(mpc_out["p_dch_blocks_kw"].sum() - mpc_out["p_ch_blocks_kw"].sum())

    anomaly = analyze_telemetry_anomalies(
        {
            "pv_kw": pv_kw,
            "ev_kw": ev_total_kw,
            "grid_kw": grid_kw,
            "soc_dt_kwh": bess_soc_kwh,
            "soc_raw_kwh": soc_raw_kwh,
            "aoi_sec": aoi_sec,
        },
        CFG,
    )

    packet = {
        "timestamp_utc": dt.datetime.fromtimestamp(now_epoch, tz=dt.timezone.utc).isoformat(),
        "hhmmss": str(raw.get("hhmmss", now_local.strftime("%H:%M:%S"))),
        "minute_of_day": minute_of_day,
        "source": str(raw.get("source", "edge-gateway")),
        "pv_kw": round(pv_kw, 2),
        "ev_kw": round(ev_total_kw, 2),
        "ev_chargers_kw": [round(float(v), 2) for v in ev_arr],
        "bess_soc_kwh": round(bess_soc_kwh, 2),
        "bess_soc_pct": round(100.0 * bess_soc_kwh / CFG.bess_capacity_kwh, 1),
        "bess_kw": round(bess_kw, 2),
        "grid_kw": round(grid_kw, 2),
        "soc_raw_kwh": round(soc_raw_kwh, 2),
        "e_ref_kwh": round(e_ref_target, 2),
        "aoi_sec_at_ingest": round(aoi_sec, 2),
        "mpc": {
            "recommended_bess_kw": round(rec_bess_kw, 2),
            "recommended_grid_kw": round(float(mpc_out["p_g_kw"]), 2),
            "pv_inverter_limit_kw": round(float(mpc_out["pv_lim_kw"]), 2),
            "solve_ms": round(float(mpc_out["solve_ms"]), 2),
        },
        "anomaly": anomaly,
    }

    with _LIVE_COND:
        conn = _get_live_db()
        conn.execute(
            "INSERT INTO live_packets (received_epoch, payload_json) VALUES (?, ?)",
            (now_epoch, json.dumps(packet, ensure_ascii=False)),
        )
        conn.execute(
            "DELETE FROM live_packets WHERE id NOT IN (SELECT id FROM live_packets ORDER BY id DESC LIMIT ?)",
            (_MAX_LIVE_ROWS,),
        )
        conn.commit()
        _LIVE_SEQ += 1
        _LIVE_COND.notify_all()

    return packet


def _read_live_state(limit: int = 60) -> Dict[str, Any]:
    """Return latest ingested live packet, dynamic AoI, and recent history."""
    now_epoch = time.time()
    with _LIVE_LOCK:
        conn = _get_live_db()
        rows = conn.execute(
            "SELECT id, received_epoch, payload_json FROM live_packets ORDER BY id DESC LIMIT ?",
            (limit,),
        ).fetchall()

    if not rows:
        return {
            "mode": "IDLE_WAITING",
            "packet_count": 0,
            "aoi_live_sec": None,
            "latest": None,
            "history": [],
        }

    latest_id, latest_epoch, latest_json = rows[0]
    latest = json.loads(latest_json)
    age_sec = max(0.0, now_epoch - float(latest_epoch))
    aoi_total = round(float(latest.get("aoi_sec_at_ingest", 0.0)) + age_sec, 1)

    # Re-evaluate AoI alert dynamically so UI detects stale connection in real time
    dynamic_anomaly = analyze_telemetry_anomalies(
        {
            "pv_kw": latest["pv_kw"],
            "ev_kw": latest["ev_kw"],
            "grid_kw": latest["grid_kw"],
            "soc_dt_kwh": latest["bess_soc_kwh"],
            "soc_raw_kwh": latest["soc_raw_kwh"],
            "aoi_sec": aoi_total,
        },
        CFG,
    )
    latest["anomaly"] = dynamic_anomaly

    history = []
    for _id, _ep, pj in reversed(rows):
        p = json.loads(pj)
        history.append({
            "hhmmss": p["hhmmss"],
            "pv_kw": p["pv_kw"],
            "ev_kw": p["ev_kw"],
            "grid_kw": p["grid_kw"],
            "bess_kw": p["bess_kw"],
            "bess_soc_kwh": p["bess_soc_kwh"],
            "e_ref_kwh": p["e_ref_kwh"],
        })

    return {
        "mode": "LIVE_STREAM" if age_sec <= 90.0 else "STALE_STREAM",
        "packet_count": len(rows),
        "latest_id": latest_id,
        "aoi_live_sec": aoi_total,
        "latest": latest,
        "history": history,
    }


@app.route("/")
def index() -> Any:
    return send_from_directory(app.static_folder, "index.html")


@app.route("/healthz", methods=["GET"])
def healthz() -> Any:
    return jsonify({"status": "ok"})


@app.route("/api/config", methods=["GET"])
def api_config() -> Any:
    return jsonify(config_to_dict(CFG))


@app.route("/api/overview", methods=["GET"])
def api_overview() -> Any:
    cache = _get_month_cache()
    daily_strip = []
    for d in range(CFG.sim_days):
        p_day = cache["daily_logs"]["Proposed"][d]
        r_day = cache["daily_logs"]["No opt."][d]
        s_day = cache["daily_logs"]["Proposed_Stale"][d]
        o_day = cache["daily_logs"]["Oracle"][d]
        daily_strip.append({
            "day": d + 1,
            "date": f"2026-08-{d + 1:02d}",
            "proposed_margin_vnd": p_day["adj_margin_vnd"],
            "reactive_margin_vnd": r_day["adj_margin_vnd"],
            "stale_margin_vnd": s_day["adj_margin_vnd"],
            "oracle_margin_vnd": o_day["adj_margin_vnd"],
            "proposed_end_kwh": p_day["e_end_kwh"],
            "proposed_peak_kw": p_day["max_import_1m_kw"],
            "proposed_throughput_kwh": p_day["bess_throughput_kwh"],
            "stale_throughput_kwh": s_day["bess_throughput_kwh"],
            "pv_kwh": round(sum(p_day["series_15m"]["pv_avail_kw"]) * 0.25, 1),
            "ev_kwh": round(p_day["ev_delivered_kwh"], 1),
        })

    return jsonify({
        "generated_at": cache.get("generated_at"),
        "summary": cache["summary"],
        "highlights": cache["highlights"],
        "paper_reference": cache.get("paper_reference", {}),
        "daily_strip": daily_strip,
    })


@app.route("/api/day/<int:day>", methods=["GET"])
def api_day(day: int) -> Any:
    if day < 1 or day > CFG.sim_days:
        return jsonify({"error": f"Day must be in 1..{CFG.sim_days}"}), 400
    cache = _get_month_cache()
    tel = _get_telemetry()
    d_idx = day - 1

    chg_15m = {}
    for c_idx, chg in enumerate(CFG.chargers):
        arr = tel["ev_chargers_1m"][d_idx, :, c_idx].reshape(96, 15).mean(axis=1)
        chg_15m[chg.charger_id] = [round(float(v), 2) for v in arr]

    strategies_payload = {}
    for s_name, days_list in cache["daily_logs"].items():
        strategies_payload[s_name] = days_list[d_idx]

    return jsonify({
        "day": day,
        "date": f"2026-08-{day:02d}",
        "cloud_factor": round(float(tel["cloud_factors"][d_idx]), 2),
        "chargers_15m": chg_15m,
        "strategies": strategies_payload,
    })


@app.route("/api/telemetry/ingest", methods=["POST"])
def api_telemetry_ingest() -> Any:
    """Ingest a real-time telemetry snapshot from VinUni Edge Gateway or simulator."""
    expected_key = os.environ.get("VINUNI_INGEST_KEY", "").strip()
    if expected_key:
        provided = request.headers.get("X-API-Key", "").strip()
        if provided != expected_key:
            return jsonify({"error": "Invalid or missing X-API-Key"}), 401

    raw = request.get_json(silent=True) or {}
    packet = _ingest_live_packet(raw)
    return jsonify({"accepted": True, "packet": packet})


@app.route("/api/live/latest", methods=["GET"])
def api_live_latest() -> Any:
    limit = int(np.clip(int(request.args.get("limit", 60)), 1, _MAX_LIVE_ROWS))
    return jsonify(_read_live_state(limit=limit))


@app.route("/api/live/stream", methods=["GET"])
def api_live_stream() -> Any:
    """Server-Sent Events stream pushing live telemetry & MPC state to connected browsers."""

    @stream_with_context
    def event_generator():
        last_seq = -1
        # Send immediate initial snapshot
        yield f"data: {json.dumps(_read_live_state(limit=60), ensure_ascii=False)}\n\n"
        while True:
            with _LIVE_COND:
                if _LIVE_SEQ == last_seq:
                    _LIVE_COND.wait(timeout=4.0)
                last_seq = _LIVE_SEQ
            state = _read_live_state(limit=60)
            yield f"data: {json.dumps(state, ensure_ascii=False)}\n\n"

    return Response(
        event_generator(),
        mimetype="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@app.route("/api/live/simulate-step", methods=["POST"])
def api_live_simulate_step() -> Any:
    """Generate and ingest one realistic live packet (for live demo / browser Edge feed)."""
    data = request.get_json(silent=True) or {}
    day = int(np.clip(int(data.get("day", 7)), 1, CFG.sim_days))
    minute = int(np.clip(int(data.get("minute", 720)), 0, 1439))
    inject_stale = bool(data.get("inject_stale", False))

    tel = _get_telemetry()
    cache = _get_month_cache()
    d_idx = day - 1
    step15 = minute // 15
    series = cache["daily_logs"]["Proposed"][d_idx]["series_15m"]

    pv_kw = float(tel["pv_1m"][d_idx, minute])
    ev_arr = [float(v) for v in tel["ev_chargers_1m"][d_idx, minute]]
    soc_dt = float(series["soc_kwh"][step15])
    bess_kw = float(series["bess_dch_kw"][step15] - series["bess_ch_kw"][step15])
    grid_kw = float(series["grid_kw"][step15])

    packet = _ingest_live_packet({
        "minute_of_day": minute,
        "hhmmss": f"{minute // 60:02d}:{minute % 60:02d}:00",
        "source": "vinuni-edge-sim",
        "pv_kw": pv_kw,
        "ev_chargers_kw": ev_arr,
        "bess_soc_kwh": soc_dt,
        "bess_kw": bess_kw,
        "grid_kw": grid_kw,
        "soc_raw_kwh": CFG.stale_telemetry_kwh if inject_stale else soc_dt,
        "aoi_sec": 38.0 if inject_stale else 2.2,
    })
    return jsonify({"accepted": True, "packet": packet})


@app.route("/api/live/clear", methods=["POST"])
def api_live_clear() -> Any:
    global _LIVE_SEQ
    with _LIVE_COND:
        conn = _get_live_db()
        conn.execute("DELETE FROM live_packets")
        conn.commit()
        _LIVE_SEQ += 1
        _LIVE_COND.notify_all()
    return jsonify({"cleared": True})


@app.route("/api/simulate/whatif", methods=["POST"])
def api_whatif() -> Any:
    """Run live HiGHS Day-Ahead MILP + 1-min MPC simulation for a chosen day & parameters."""
    data = request.get_json(silent=True) or {}
    day = int(np.clip(int(data.get("day", 7)), 1, CFG.sim_days))
    cloud_scale = float(np.clip(float(data.get("cloud_scale", 1.0)), 0.2, 1.5))
    ev_scale = float(np.clip(float(data.get("ev_scale", 1.0)), 0.4, 1.6))
    demand_charge_vnd = float(np.clip(float(data.get("demand_charge_vnd", 0.0)), 0.0, 200000.0))
    degradation_vnd = float(np.clip(float(data.get("degradation_vnd", 0.0)), 0.0, 3000.0))
    init_soc_kwh = float(np.clip(float(data.get("initial_soc_kwh", CFG.e_init_kwh)), 16.0, 80.0))
    use_stale = bool(data.get("use_stale_state", False))
    stale_kwh = float(np.clip(float(data.get("stale_state_kwh", CFG.stale_telemetry_kwh)), 8.0, 80.0))

    tel = _get_telemetry()
    d_idx = day - 1

    pv_1m = np.minimum(tel["pv_1m"][d_idx] * cloud_scale, CFG.pv_ac_limit_kw)
    ev_chg_1m = tel["ev_chargers_1m"][d_idx].copy() * ev_scale
    for c_idx, chg in enumerate(CFG.chargers):
        ev_chg_1m[:, c_idx] = np.clip(ev_chg_1m[:, c_idx], 0.0, chg.max_kw)

    cs_15m = clearsky_profile_15m(day, CFG)
    prev_pv = downsample_1m_to_15m(tel["pv_1m"][d_idx - 1]) if d_idx > 0 else None
    prev_cs = clearsky_profile_15m(day - 1, CFG) if d_idx > 0 else None
    pv_hat_15m, k_prev = forecast_pv_day_ahead(day, prev_pv, prev_cs, CFG)
    pv_hat_15m = np.minimum(pv_hat_15m * cloud_scale, CFG.pv_ac_limit_kw)

    ev_hist = (
        np.concatenate([downsample_1m_to_15m(tel["ev_total_1m"][k]) for k in range(d_idx)])
        if d_idx > 0
        else None
    )
    ev_hat_15m = forecast_ev_day_ahead(day, ev_hist, CFG) * ev_scale

    init_blocks = (init_soc_kwh / 2.0, init_soc_kwh / 2.0)

    t0 = time.perf_counter()
    reactive_res = simulate_day_closed_loop(
        strategy="No opt.",
        day_of_month=day,
        pv_1m=pv_1m,
        ev_chargers_1m=ev_chg_1m,
        cs_15m=cs_15m,
        price_1m=tel["price_1m"],
        init_block_energies_kwh=init_blocks,
        cfg=CFG,
    )
    proposed_res = simulate_day_closed_loop(
        strategy="Proposed_Stale" if use_stale else "Proposed",
        day_of_month=day,
        pv_1m=pv_1m,
        ev_chargers_1m=ev_chg_1m,
        cs_15m=cs_15m,
        price_1m=tel["price_1m"],
        init_block_energies_kwh=init_blocks,
        pv_hat_15m=pv_hat_15m,
        ev_hat_15m=ev_hat_15m,
        cfg=CFG,
        demand_charge_vnd_per_kw=demand_charge_vnd,
        degradation_vnd_per_kwh=degradation_vnd,
        planner_init_kwh=stale_kwh if use_stale else None,
    )
    total_wall_ms = (time.perf_counter() - t0) * 1000.0

    def net_metrics(res: Dict[str, Any]) -> Dict[str, Any]:
        dem_cost = (demand_charge_vnd / 30.0) * res["max_import_1m_kw"]
        deg_cost = degradation_vnd * res["bess_throughput_kwh"]
        net_margin = res["adj_margin_vnd"] - dem_cost - deg_cost
        return {
            **res,
            "demand_charge_daily_vnd": round(dem_cost, 1),
            "degradation_daily_vnd": round(deg_cost, 1),
            "net_margin_vnd": round(net_margin, 1),
        }

    r_net = net_metrics(reactive_res)
    p_net = net_metrics(proposed_res)
    delta_net = p_net["net_margin_vnd"] - r_net["net_margin_vnd"]

    return jsonify({
        "day": day,
        "params": {
            "cloud_scale": cloud_scale,
            "ev_scale": ev_scale,
            "demand_charge_vnd": demand_charge_vnd,
            "degradation_vnd": degradation_vnd,
            "initial_soc_kwh": init_soc_kwh,
            "use_stale_state": use_stale,
            "stale_state_kwh": stale_kwh,
            "pv_k_prev": round(k_prev, 3),
        },
        "total_wall_ms": round(total_wall_ms, 1),
        "reactive": r_net,
        "proposed": p_net,
        "delta": {
            "net_margin_vnd": round(delta_net, 1),
            "adj_margin_vnd": round(p_net["adj_margin_vnd"] - r_net["adj_margin_vnd"], 1),
            "grid_cost_vnd": round(p_net["grid_cost_vnd"] - r_net["grid_cost_vnd"], 1),
            "peak_1m_kw": round(p_net["max_import_1m_kw"] - r_net["max_import_1m_kw"], 2),
            "throughput_kwh": round(p_net["bess_throughput_kwh"] - r_net["bess_throughput_kwh"], 2),
        },
    })


@app.route("/api/analytics/anomaly", methods=["POST"])
def api_anomaly() -> Any:
    payload = request.get_json(silent=True) or {}
    t0 = time.perf_counter()
    res = analyze_telemetry_anomalies(payload, CFG)
    res["processing_ms"] = round((time.perf_counter() - t0) * 1000.0, 3)
    return jsonify(res)


@app.route("/api/benchmark/rtt", methods=["POST"])
def api_benchmark_rtt() -> Any:
    """Benchmark 500 local requests against the DT anomaly-detection pipeline."""
    data = request.get_json(silent=True) or {}
    n_req = int(np.clip(int(data.get("n_requests", 500)), 50, 1000))
    sample = {
        "pv_kw": 34.2,
        "ev_kw": 38.5,
        "grid_kw": 26.4,
        "soc_dt_kwh": 46.8,
        "soc_raw_kwh": 45.9,
        "aoi_sec": 2.4,
    }

    rtts_ms = []
    succeeded = 0
    with app.test_client() as client:
        for _ in range(n_req):
            t0 = time.perf_counter()
            resp = client.post("/api/analytics/anomaly", json=sample)
            elapsed_ms = (time.perf_counter() - t0) * 1000.0
            if resp.status_code == 200:
                succeeded += 1
            rtts_ms.append(elapsed_ms)

    arr = np.asarray(rtts_ms, dtype=float)
    return jsonify({
        "requests_total": n_req,
        "requests_succeeded": succeeded,
        "mean_rtt_ms": round(float(arr.mean()), 3),
        "median_rtt_ms": round(float(np.median(arr)), 3),
        "p95_rtt_ms": round(float(np.percentile(arr, 95)), 3),
        "max_rtt_ms": round(float(arr.max()), 3),
        "paper_reference": {
            "mean_rtt_ms": 2.84,
            "median_rtt_ms": 2.61,
            "p95_rtt_ms": 3.44,
            "max_rtt_ms": 55.51,
        },
    })


@app.route("/api/control/supervise", methods=["POST"])
def api_supervise() -> Any:
    """Compute live next-minute MPC setpoint recommendation + OT interlock verification."""
    data = request.get_json(silent=True) or {}
    day = int(np.clip(int(data.get("day", 7)), 1, CFG.sim_days))
    minute = int(np.clip(int(data.get("minute", 1080)), 0, 1439))
    action = str(data.get("action", "preview"))

    tel = _get_telemetry()
    cache = _get_month_cache()
    d_idx = day - 1
    step15 = minute // 15

    prop_series = cache["daily_logs"]["Proposed"][d_idx]["series_15m"]
    soc_now = float(prop_series["soc_kwh"][step15])
    e_ref_next = float(prop_series["e_ref_kwh"][min(95, step15 + 1)])
    pv_now = float(tel["pv_1m"][d_idx, minute])
    ev_req = tel["ev_chargers_1m"][d_idx, minute]

    mpc_out = solve_realtime_mpc_step(
        minute_of_day=minute,
        pv_now_kw=pv_now,
        ev_chargers_now_kw=ev_req,
        block_energies_kwh=(soc_now / 2.0, soc_now / 2.0),
        e_ref_target_kwh=e_ref_next,
        cfg=CFG,
    )

    p_bess_net_kw = float(mpc_out["p_dch_blocks_kw"].sum() - mpc_out["p_ch_blocks_kw"].sum())
    interlocks = {
        "soc_within_bounds": bool(CFG.total_reserve_kwh - 0.5 <= soc_now <= CFG.bess_capacity_kwh),
        "grid_below_limit": bool(mpc_out["p_g_kw"] <= CFG.grid_limit_kw),
        "zero_export_enforced": True,
        "ot_local_authority": "ACTIVE (OBSERVE_ONLY — physical PLC interlocks untouched)",
    }

    record = {
        "timestamp": time.strftime("%H:%M:%S"),
        "day": day,
        "minute": minute,
        "hhmm": f"{minute // 60:02d}:{minute % 60:02d}",
        "action": action,
        "pv_now_kw": round(pv_now, 2),
        "ev_demand_kw": round(float(ev_req.sum()), 2),
        "recommended_bess_kw": round(p_bess_net_kw, 2),
        "recommended_grid_kw": round(mpc_out["p_g_kw"], 2),
        "pv_inverter_limit_kw": round(mpc_out["pv_lim_kw"], 2),
        "mpc_solve_ms": round(mpc_out["solve_ms"], 2),
        "interlocks": interlocks,
    }
    if action in ("approve", "reject"):
        _SUPERVISORY_LOG.insert(0, record)
        del _SUPERVISORY_LOG[12:]

    return jsonify({
        **record,
        "history": _SUPERVISORY_LOG,
    })


if __name__ == "__main__":
    port = int(os.environ.get("PORT", "8060"))
    host = os.environ.get("HOST", "0.0.0.0" if "PORT" in os.environ else "127.0.0.1")
    app.run(host=host, port=port, debug=False, threaded=True)
