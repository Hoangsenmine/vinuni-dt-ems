"""Automated verification tests for the VinUni PV-BESS EVCS Digital Twin engine & API."""

from __future__ import annotations

import os
import sys

import numpy as np
import pytest

_TESTS_DIR = os.path.dirname(os.path.abspath(__file__))
_PKG_DIR = os.path.dirname(_TESTS_DIR)
_ROOT = os.path.dirname(_PKG_DIR)
for _p in (_PKG_DIR, _ROOT):
    if _p not in sys.path:
        sys.path.insert(0, _p)

try:
    from vinuni_dt_web.app import app
    from vinuni_dt_web.config import CFG
    from vinuni_dt_web.ems_controller import simulate_day_closed_loop, solve_day_ahead_milp, solve_realtime_mpc_step
    from vinuni_dt_web.forecasters import downsample_1m_to_15m, forecast_ev_day_ahead, forecast_pv_day_ahead
    from vinuni_dt_web.telemetry_sim import clearsky_profile_15m, generate_month_telemetry
except ImportError:
    from app import app
    from config import CFG
    from ems_controller import simulate_day_closed_loop, solve_day_ahead_milp, solve_realtime_mpc_step
    from forecasters import downsample_1m_to_15m, forecast_ev_day_ahead, forecast_pv_day_ahead
    from telemetry_sim import clearsky_profile_15m, generate_month_telemetry


@pytest.fixture(scope="module")
def telemetry():
    return generate_month_telemetry(CFG)


def test_telemetry_calibration_and_bounds(telemetry):
    ev_kwh = float(telemetry["ev_total_1m"].sum() / 60.0)
    assert 22780.0 <= ev_kwh <= 22800.0
    assert float(telemetry["pv_1m"].max()) <= CFG.pv_ac_limit_kw + 1e-6
    assert float(telemetry["pv_1m"].min()) >= 0.0


def test_day_ahead_milp_and_mpc_physics(telemetry):
    cs_15m = clearsky_profile_15m(7, CFG)
    pv_hat, k_prev = forecast_pv_day_ahead(7, downsample_1m_to_15m(telemetry["pv_1m"][5]), clearsky_profile_15m(6, CFG), CFG)
    ev_hist = np.concatenate([downsample_1m_to_15m(telemetry["ev_total_1m"][k]) for k in range(6)])
    ev_hat = forecast_ev_day_ahead(7, ev_hist, CFG)
    assert 0.0 <= k_prev <= 1.0

    da = solve_day_ahead_milp(pv_hat, ev_hat, cs_15m, (20.0, 20.0), CFG)
    assert len(da["e_ref_1m"]) == 1440
    assert float(da["e_total_15m"][-1]) >= CFG.e_target_kwh - 1e-3

    # Verify MPC step produces no simultaneous charge/discharge and obeys grid limit
    mpc = solve_realtime_mpc_step(
        minute_of_day=1080,
        pv_now_kw=5.0,
        ev_chargers_now_kw=telemetry["ev_chargers_1m"][6, 1080],
        block_energies_kwh=(25.0, 25.0),
        e_ref_target_kwh=35.0,
        cfg=CFG,
    )
    assert mpc["p_g_kw"] <= CFG.grid_limit_kw + 1e-6
    for ch, dch in zip(mpc["p_ch_blocks_kw"], mpc["p_dch_blocks_kw"]):
        assert not (ch > 1e-4 and dch > 1e-4)


def test_proposed_beats_reactive_and_stale_increases_throughput(telemetry):
    d_idx = 9  # Day 10
    cs_15m = clearsky_profile_15m(10, CFG)
    pv_hat, _ = forecast_pv_day_ahead(10, downsample_1m_to_15m(telemetry["pv_1m"][d_idx - 1]), clearsky_profile_15m(9, CFG), CFG)
    ev_hist = np.concatenate([downsample_1m_to_15m(telemetry["ev_total_1m"][k]) for k in range(d_idx)])
    ev_hat = forecast_ev_day_ahead(10, ev_hist, CFG)

    reactive = simulate_day_closed_loop(
        "No opt.", 10, telemetry["pv_1m"][d_idx], telemetry["ev_chargers_1m"][d_idx],
        cs_15m, telemetry["price_1m"], (20.0, 20.0), cfg=CFG
    )
    proposed = simulate_day_closed_loop(
        "Proposed", 10, telemetry["pv_1m"][d_idx], telemetry["ev_chargers_1m"][d_idx],
        cs_15m, telemetry["price_1m"], (20.0, 20.0), pv_hat_15m=pv_hat, ev_hat_15m=ev_hat, cfg=CFG
    )
    stale = simulate_day_closed_loop(
        "Proposed_Stale", 10, telemetry["pv_1m"][d_idx], telemetry["ev_chargers_1m"][d_idx],
        cs_15m, telemetry["price_1m"], (20.0, 20.0), pv_hat_15m=pv_hat, ev_hat_15m=ev_hat, cfg=CFG
    )

    assert proposed["adj_margin_vnd"] > reactive["adj_margin_vnd"]
    assert proposed["grid_peak_kwh"] <= reactive["grid_peak_kwh"]
    assert stale["bess_throughput_kwh"] > proposed["bess_throughput_kwh"]
    assert all(0.0 <= s <= CFG.bess_capacity_kwh + 1e-6 for s in proposed["series_15m"]["soc_kwh"])


def test_flask_api_endpoints():
    with app.test_client() as client:
        r_hz = client.get("/healthz")
        assert r_hz.status_code == 200
        assert r_hz.get_json()["status"] == "ok"

        r_cfg = client.get("/api/config")
        assert r_cfg.status_code == 200
        assert r_cfg.get_json()["bess"]["capacity_kwh"] == 80.0

        r_ov = client.get("/api/overview")
        assert r_ov.status_code == 200
        ov = r_ov.get_json()
        assert ov["summary"]["Proposed"]["adj_margin_mvnd"] > ov["summary"]["No opt."]["adj_margin_mvnd"]
        assert ov["summary"]["Proposed_Stale"]["bess_throughput_mwh"] > ov["summary"]["Proposed"]["bess_throughput_mwh"]

        r_day = client.get("/api/day/7")
        assert r_day.status_code == 200
        assert len(r_day.get_json()["strategies"]["Proposed"]["series_15m"]["soc_kwh"]) == 96

        r_an = client.post("/api/analytics/anomaly", json={"soc_dt_kwh": 40.0, "soc_raw_kwh": 12.0, "aoi_sec": 45.0})
        assert r_an.status_code == 200
        assert r_an.get_json()["status"] == "critical"

        r_rtt = client.post("/api/benchmark/rtt", json={"n_requests": 100})
        assert r_rtt.status_code == 200
        assert r_rtt.get_json()["requests_succeeded"] == 100

        r_sup = client.post("/api/control/supervise", json={"day": 7, "minute": 1080, "action": "approve"})
        assert r_sup.status_code == 200
        assert r_sup.get_json()["interlocks"]["zero_export_enforced"] is True

        r_wi = client.post("/api/simulate/whatif", json={"day": 7, "demand_charge_vnd": 60000, "degradation_vnd": 500})
        assert r_wi.status_code == 200
        assert "delta" in r_wi.get_json()

        # Live telemetry ingestion with ISO-8601 UTC+7 timestamps, time sync, DA replan & energy integration
        r_clr = client.post("/api/live/clear")
        assert r_clr.status_code == 200

        import datetime as dt
        tz7 = dt.timezone(dt.timedelta(hours=7))
        t1 = (dt.datetime.now(tz7) - dt.timedelta(seconds=65)).replace(microsecond=0)
        t2 = dt.datetime.now(tz7).replace(microsecond=0)

        r_ing1 = client.post("/api/telemetry/ingest", json={
            "timestamp": t1.isoformat(),
            "pv_kw": 32.5,
            "ev_chargers_kw": [8.0, 6.0, 0.0, 22.0],
            "bess_soc_kwh": 48.0,
            "bess_kw": -10.0,
            "grid_kw": 13.5,
            "soc_raw_kwh": 12.0,
            "source": "pytest-edge",
        })
        assert r_ing1.status_code == 200
        pkt1 = r_ing1.get_json()["packet"]
        assert pkt1["aoi_sec_at_ingest"] >= 60.0
        assert pkt1["anomaly"]["status"] == "critical"
        assert pkt1["da_solve_ms"] > 0.0
        assert "solve_ms" in pkt1["mpc"]

        # Second fresh packet 65s later integrates energy & updates DT state
        r_ing2 = client.post("/api/telemetry/ingest", json={
            "timestamp": t2.isoformat(),
            "pv_kw": 35.0,
            "ev_chargers_kw": [8.0, 6.0, 0.0, 22.0],
            "bess_soc_kwh": 48.2,
            "bess_kw": -10.0,
            "grid_kw": 11.0,
            "soc_raw_kwh": 48.2,
            "source": "pytest-edge",
        })
        assert r_ing2.status_code == 200
        pkt2 = r_ing2.get_json()["packet"]
        assert pkt2["dt_step_sec"] > 0.0
        assert pkt2["totals"]["ev_kwh"] > 0.0
        assert pkt2["anomaly"]["status"] == "healthy"

        r_rep = client.post("/api/live/replan-da", json={"k_prev": 0.8})
        assert r_rep.status_code == 200
        assert r_rep.get_json()["replanned"] is True

        r_lat = client.get("/api/live/latest")
        assert r_lat.status_code == 200
        lat = r_lat.get_json()
        assert lat["mode"] == "LIVE_STREAM"
        assert lat["packet_count"] >= 2
        assert lat["da_plan"] is not None

        r_sim = client.post("/api/live/simulate-step", json={"day": 7, "minute": 720, "inject_stale": False})
        assert r_sim.status_code == 200
        assert r_sim.get_json()["accepted"] is True

        client.post("/api/live/clear")
