"""Real-time Time Synchronization, DT State Estimation, and Live DA+MPC Engine.

When external telemetry packets arrive at `/api/telemetry/ingest`, this module:
  1. Synchronizes timestamps to UTC+7 (Asia/Ho_Chi_Minh), computing true Age-of-
     Information (AoI = server_epoch - source_epoch) and clock skew.
  2. Automatically triggers Day-Ahead MILP (`solve_day_ahead_milp`) whenever a new
     calendar day begins (or on explicit replan), using astronomical clear-sky
     for that date and DT-synchronized BESS energy state.
  3. Solves 1-min MPC (`solve_realtime_mpc_step`) against the live Day-Ahead
     soft energy reference `e_ref_1m`, integrating cumulative live energy & margin.
  4. Persists packets, Day-Ahead plans, and session state in SQLite.
"""

from __future__ import annotations

import datetime as dt
import json
import os
import sqlite3
import threading
import time
from typing import Any, Dict, List, Optional, Tuple

import numpy as np

try:
    from .config import CFG, VinUniStationConfig
    from .ems_controller import solve_day_ahead_milp, solve_realtime_mpc_step
    from .forecasters import forecast_ev_day_ahead, forecast_pv_day_ahead
    from .telemetry_sim import analyze_telemetry_anomalies, clearsky_profile_15m
except ImportError:
    from config import CFG, VinUniStationConfig
    from ems_controller import solve_day_ahead_milp, solve_realtime_mpc_step
    from forecasters import forecast_ev_day_ahead, forecast_pv_day_ahead
    from telemetry_sim import analyze_telemetry_anomalies, clearsky_profile_15m

TZ_VN = dt.timezone(dt.timedelta(hours=7))


def parse_sync_timestamp(
    raw: Dict[str, Any],
    server_epoch: Optional[float] = None,
) -> Dict[str, Any]:
    """Parse payload timestamp (ISO-8601 or Unix epoch s/ms) and synchronize to UTC+7."""
    srv_epoch = time.time() if server_epoch is None else float(server_epoch)
    srv_local = dt.datetime.fromtimestamp(srv_epoch, tz=TZ_VN)

    ts_val = raw.get("timestamp")
    has_explicit_ts = ts_val is not None and str(ts_val).strip() != ""

    if has_explicit_ts:
        if isinstance(ts_val, (int, float)):
            ep = float(ts_val)
            if ep > 1e12:  # milliseconds
                ep /= 1000.0
            src_dt = dt.datetime.fromtimestamp(ep, tz=TZ_VN)
        else:
            ts_str = str(ts_val).strip()
            if ts_str.endswith("Z"):
                ts_str = ts_str[:-1] + "+00:00"
            parsed = dt.datetime.fromisoformat(ts_str)
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=TZ_VN)
            src_dt = parsed.astimezone(TZ_VN)
        src_epoch = src_dt.timestamp()
        clock_skew_sec = src_epoch - srv_epoch
        # True AoI from clock difference; if user also passes explicit aoi_sec >= 0, take max if needed
        measured_aoi = max(0.0, srv_epoch - src_epoch)
        if "aoi_sec" in raw and raw["aoi_sec"] is not None:
            aoi_at_ingest = max(measured_aoi, max(0.0, float(raw["aoi_sec"])))
        else:
            aoi_at_ingest = measured_aoi
    else:
        src_dt = srv_local
        if "minute_of_day" in raw and raw["minute_of_day"] is not None:
            mod = int(raw["minute_of_day"]) % 1440
            src_dt = srv_local.replace(hour=mod // 60, minute=mod % 60, second=0, microsecond=0)
        src_epoch = src_dt.timestamp()
        clock_skew_sec = 0.0
        aoi_at_ingest = max(0.0, float(raw.get("aoi_sec", 0.0)))

    minute_of_day = int(raw.get("minute_of_day", src_dt.hour * 60 + src_dt.minute)) % 1440
    return {
        "has_explicit_ts": has_explicit_ts,
        "server_epoch": srv_epoch,
        "server_local_str": srv_local.strftime("%Y-%m-%d %H:%M:%S"),
        "source_epoch": src_epoch,
        "source_local": src_dt,
        "source_local_str": src_dt.strftime("%Y-%m-%d %H:%M:%S"),
        "source_iso": src_dt.isoformat(),
        "date_str": src_dt.strftime("%Y-%m-%d"),
        "day_of_month": src_dt.day,
        "hhmmss": str(raw.get("hhmmss", src_dt.strftime("%H:%M:%S"))),
        "minute_of_day": minute_of_day,
        "aoi_at_ingest": round(aoi_at_ingest, 2),
        "clock_skew_sec": round(clock_skew_sec, 2),
    }


class LiveDTEngine:
    """Thread-safe, SQLite-backed real-time Digital Twin state & optimization engine."""

    def __init__(self, db_path: str, cfg: VinUniStationConfig = CFG, max_rows: int = 240) -> None:
        self.db_path = db_path
        self.cfg = cfg
        self.max_rows = max_rows
        self._lock = threading.Lock()
        self.cond = threading.Condition(self._lock)
        self.seq = 0
        self._conn: Optional[sqlite3.Connection] = None

    def _get_conn(self) -> sqlite3.Connection:
        if self._conn is None:
            os.makedirs(os.path.dirname(self.db_path), exist_ok=True)
            conn = sqlite3.connect(self.db_path, check_same_thread=False)
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS live_packets (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    received_epoch REAL NOT NULL,
                    source_epoch REAL NOT NULL,
                    payload_json TEXT NOT NULL
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS live_kv (
                    k TEXT PRIMARY KEY,
                    v TEXT NOT NULL
                )
                """
            )
            # Migrate older schema if source_epoch column didn't exist
            cols = [r[1] for r in conn.execute("PRAGMA table_info(live_packets)").fetchall()]
            if "source_epoch" not in cols:
                conn.execute("DROP TABLE live_packets")
                conn.execute(
                    """
                    CREATE TABLE live_packets (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        received_epoch REAL NOT NULL,
                        source_epoch REAL NOT NULL,
                        payload_json TEXT NOT NULL
                    )
                    """
                )
            conn.commit()
            self._conn = conn
        return self._conn

    def _kv_get(self, key: str, default: Any = None) -> Any:
        row = self._get_conn().execute("SELECT v FROM live_kv WHERE k = ?", (key,)).fetchone()
        return json.loads(row[0]) if row else default

    def _kv_set(self, key: str, val: Any) -> None:
        self._get_conn().execute(
            "INSERT OR REPLACE INTO live_kv (k, v) VALUES (?, ?)",
            (key, json.dumps(val, ensure_ascii=False)),
        )

    def _plan_day_ahead(self, day_of_month: int, date_str: str, dt_soc_kwh: float, k_prev: float = 0.72) -> Dict[str, Any]:
        """Solve live Day-Ahead MILP for the active calendar day from DT-synchronized SoC."""
        d_clamped = max(1, min(self.cfg.sim_days, int(day_of_month)))
        cs_15m = clearsky_profile_15m(d_clamped, self.cfg)
        pv_hat_15m = np.minimum(np.clip(k_prev, 0.1, 1.0) * cs_15m, self.cfg.pv_ac_limit_kw)
        ev_hat_15m = forecast_ev_day_ahead(d_clamped, None, self.cfg)

        init_blocks = (dt_soc_kwh / 2.0, dt_soc_kwh / 2.0)
        da = solve_day_ahead_milp(
            pv_hat_15m=pv_hat_15m,
            ev_hat_15m=ev_hat_15m,
            cs_15m=cs_15m,
            init_block_energies_kwh=init_blocks,
            cfg=self.cfg,
        )
        plan = {
            "date_str": date_str,
            "init_soc_kwh": round(dt_soc_kwh, 2),
            "k_prev": round(float(k_prev), 3),
            "da_solve_ms": round(float(da["solve_ms"]), 2),
            "e_ref_1m": [round(float(v), 2) for v in da["e_ref_1m"].tolist()],
            "e_total_15m": [round(float(v), 2) for v in da["e_total_15m"].tolist()],
        }
        self._kv_set("da_plan", plan)
        return plan

    def replan_day_ahead(self, k_prev: float = 0.72) -> Dict[str, Any]:
        """Force re-optimization of the Day-Ahead MILP from the current DT state."""
        with self.cond:
            state = self._kv_get("dt_state", {})
            now_local = dt.datetime.now(TZ_VN)
            soc = float(state.get("dt_soc_kwh", self.cfg.e_init_kwh))
            date_str = state.get("date_str", now_local.strftime("%Y-%m-%d"))
            day_num = int(state.get("day_of_month", now_local.day))
            plan = self._plan_day_ahead(day_num, date_str, soc, k_prev=k_prev)
            self._get_conn().commit()
            self.seq += 1
            self.cond.notify_all()
            return plan

    def ingest_packet(self, raw: Dict[str, Any]) -> Dict[str, Any]:
        """Synchronize timestamp, update DT state & cumulative metrics, solve DA+MPC, and store."""
        sync = parse_sync_timestamp(raw)
        pv_kw = float(np.clip(float(raw.get("pv_kw", 0.0)), 0.0, self.cfg.pv_ac_limit_kw))

        if "ev_chargers_kw" in raw and isinstance(raw["ev_chargers_kw"], list) and len(raw["ev_chargers_kw"]) == 4:
            ev_arr = np.array([
                min(chg.max_kw, max(0.0, float(raw["ev_chargers_kw"][i])))
                for i, chg in enumerate(self.cfg.chargers)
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
        bess_kw = float(np.clip(float(raw.get("bess_kw", 0.0)), -self.cfg.bess_pack_nameplate_kw, self.cfg.bess_pack_nameplate_kw))
        grid_kw = float(np.clip(float(raw.get("grid_kw", max(0.0, ev_total_kw - pv_kw - bess_kw))), 0.0, self.cfg.grid_limit_kw))
        tou_period = self.cfg.tou_period_at_minute(sync["minute_of_day"])
        tou_price = self.cfg.tou_price_at_minute(sync["minute_of_day"])

        with self.cond:
            prev_state = self._kv_get("dt_state")
            da_plan = self._kv_get("da_plan")

            # Compute synchronized DT BESS energy state
            raw_soc_in = raw.get("soc_raw_kwh")
            bess_soc_in = raw.get("bess_soc_kwh")

            if prev_state is None:
                dt_soc_kwh = float(np.clip(
                    float(bess_soc_in if bess_soc_in is not None else self.cfg.e_init_kwh),
                    0.0,
                    self.cfg.bess_capacity_kwh,
                ))
                dt_hours = 0.0
                totals = {
                    "ev_kwh": 0.0,
                    "pv_kwh": 0.0,
                    "grid_kwh": 0.0,
                    "bess_throughput_kwh": 0.0,
                    "ev_revenue_vnd": 0.0,
                    "grid_cost_vnd": 0.0,
                    "margin_vnd": 0.0,
                }
            else:
                prev_ep = float(prev_state["last_source_epoch"])
                dt_sec = sync["source_epoch"] - prev_ep
                # Cap integration step at 15 min (0.25 h) to avoid huge jumps on gaps/replays
                dt_hours = float(np.clip(dt_sec / 3600.0, 0.0, 0.25)) if dt_sec > 0 else 0.0

                # Dead-reckon DT energy from previous BESS power if telemetry is stale (AoI > 30s)
                # Otherwise synchronize to fresh measurement `bess_soc_kwh`
                prev_soc = float(prev_state["dt_soc_kwh"])
                prev_bess_kw = float(prev_state.get("last_bess_kw", bess_kw))
                if prev_bess_kw >= 0:  # discharging
                    dead_reckoned = prev_soc - dt_hours * (prev_bess_kw / self.cfg.eta_dch)
                else:  # charging
                    dead_reckoned = prev_soc + dt_hours * ((-prev_bess_kw) * self.cfg.eta_ch)
                dead_reckoned = float(np.clip(dead_reckoned, 0.0, self.cfg.bess_capacity_kwh))

                if bess_soc_in is not None and sync["aoi_at_ingest"] <= 30.0:
                    dt_soc_kwh = float(np.clip(float(bess_soc_in), 0.0, self.cfg.bess_capacity_kwh))
                else:
                    dt_soc_kwh = dead_reckoned

                totals = dict(prev_state["totals"])
                if dt_hours > 0.0:
                    ev_e = ev_total_kw * dt_hours
                    pv_e = pv_kw * dt_hours
                    g_e = grid_kw * dt_hours
                    b_e = abs(bess_kw) * dt_hours
                    totals["ev_kwh"] = round(totals["ev_kwh"] + ev_e, 3)
                    totals["pv_kwh"] = round(totals["pv_kwh"] + pv_e, 3)
                    totals["grid_kwh"] = round(totals["grid_kwh"] + g_e, 3)
                    totals["bess_throughput_kwh"] = round(totals["bess_throughput_kwh"] + b_e, 3)
                    totals["ev_revenue_vnd"] = round(totals["ev_revenue_vnd"] + ev_e * self.cfg.ev_service_tariff_vnd, 1)
                    totals["grid_cost_vnd"] = round(totals["grid_cost_vnd"] + g_e * tou_price, 1)
                    totals["margin_vnd"] = round(totals["ev_revenue_vnd"] - totals["grid_cost_vnd"], 1)

            soc_raw_kwh = float(np.clip(
                float(raw_soc_in if raw_soc_in is not None else (bess_soc_in if bess_soc_in is not None else dt_soc_kwh)),
                0.0,
                self.cfg.bess_capacity_kwh,
            ))

            # Trigger Day-Ahead MILP on first packet or whenever calendar date changes
            if da_plan is None or da_plan.get("date_str") != sync["date_str"]:
                da_plan = self._plan_day_ahead(sync["day_of_month"], sync["date_str"], dt_soc_kwh)

            e_ref_1m = da_plan["e_ref_1m"]
            target_idx = min(1439, sync["minute_of_day"] + self.cfg.mpc_horizon_steps - 1)
            e_ref_target = float(e_ref_1m[target_idx])

            mpc_out = solve_realtime_mpc_step(
                minute_of_day=sync["minute_of_day"],
                pv_now_kw=pv_kw,
                ev_chargers_now_kw=ev_arr,
                block_energies_kwh=(dt_soc_kwh / 2.0, dt_soc_kwh / 2.0),
                e_ref_target_kwh=e_ref_target,
                cfg=self.cfg,
            )
            rec_bess_kw = float(mpc_out["p_dch_blocks_kw"].sum() - mpc_out["p_ch_blocks_kw"].sum())

            anomaly = analyze_telemetry_anomalies(
                {
                    "pv_kw": pv_kw,
                    "ev_kw": ev_total_kw,
                    "grid_kw": grid_kw,
                    "soc_dt_kwh": dt_soc_kwh,
                    "soc_raw_kwh": soc_raw_kwh,
                    "aoi_sec": sync["aoi_at_ingest"],
                },
                self.cfg,
            )

            packet = {
                "timestamp_utc": dt.datetime.fromtimestamp(sync["server_epoch"], tz=dt.timezone.utc).isoformat(),
                "source_iso": sync["source_iso"],
                "source_local": sync["source_local_str"],
                "server_local": sync["server_local_str"],
                "date_str": sync["date_str"],
                "hhmmss": sync["hhmmss"],
                "minute_of_day": sync["minute_of_day"],
                "tou_period": tou_period,
                "tou_price_vnd": tou_price,
                "source": str(raw.get("source", "edge-gateway")),
                "pv_kw": round(pv_kw, 2),
                "ev_kw": round(ev_total_kw, 2),
                "ev_chargers_kw": [round(float(v), 2) for v in ev_arr],
                "bess_soc_kwh": round(dt_soc_kwh, 2),
                "bess_soc_pct": round(100.0 * dt_soc_kwh / self.cfg.bess_capacity_kwh, 1),
                "bess_kw": round(bess_kw, 2),
                "grid_kw": round(grid_kw, 2),
                "soc_raw_kwh": round(soc_raw_kwh, 2),
                "e_ref_kwh": round(e_ref_target, 2),
                "da_solve_ms": da_plan["da_solve_ms"],
                "da_init_soc_kwh": da_plan["init_soc_kwh"],
                "aoi_sec_at_ingest": sync["aoi_at_ingest"],
                "clock_skew_sec": sync["clock_skew_sec"],
                "dt_step_sec": round(dt_hours * 3600.0, 1),
                "totals": totals,
                "mpc": {
                    "recommended_bess_kw": round(rec_bess_kw, 2),
                    "recommended_grid_kw": round(float(mpc_out["p_g_kw"]), 2),
                    "pv_inverter_limit_kw": round(float(mpc_out["pv_lim_kw"]), 2),
                    "solve_ms": round(float(mpc_out["solve_ms"]), 2),
                },
                "anomaly": anomaly,
            }

            conn = self._get_conn()
            conn.execute(
                "INSERT INTO live_packets (received_epoch, source_epoch, payload_json) VALUES (?, ?, ?)",
                (sync["server_epoch"], sync["source_epoch"], json.dumps(packet, ensure_ascii=False)),
            )
            conn.execute(
                "DELETE FROM live_packets WHERE id NOT IN (SELECT id FROM live_packets ORDER BY id DESC LIMIT ?)",
                (self.max_rows,),
            )
            self._kv_set("dt_state", {
                "last_source_epoch": sync["source_epoch"],
                "last_bess_kw": bess_kw,
                "dt_soc_kwh": dt_soc_kwh,
                "date_str": sync["date_str"],
                "day_of_month": sync["day_of_month"],
                "totals": totals,
            })
            conn.commit()
            self.seq += 1
            self.cond.notify_all()

        return packet

    def read_state(self, limit: int = 60) -> Dict[str, Any]:
        """Return latest packet, dynamic AoI, DA plan metadata, and recent rolling history."""
        now_epoch = time.time()
        with self._lock:
            conn = self._get_conn()
            rows = conn.execute(
                "SELECT id, received_epoch, source_epoch, payload_json FROM live_packets ORDER BY id DESC LIMIT ?",
                (limit,),
            ).fetchall()
            da_plan = self._kv_get("da_plan")

        if not rows:
            return {
                "mode": "IDLE_WAITING",
                "packet_count": 0,
                "aoi_live_sec": None,
                "server_local": dt.datetime.fromtimestamp(now_epoch, tz=TZ_VN).strftime("%Y-%m-%d %H:%M:%S"),
                "latest": None,
                "da_plan": da_plan,
                "history": [],
            }

        latest_id, latest_rx, latest_src, latest_json = rows[0]
        latest = json.loads(latest_json)
        elapsed_since_rx = max(0.0, now_epoch - float(latest_rx))
        aoi_total = round(float(latest.get("aoi_sec_at_ingest", 0.0)) + elapsed_since_rx, 1)

        latest["anomaly"] = analyze_telemetry_anomalies(
            {
                "pv_kw": latest["pv_kw"],
                "ev_kw": latest["ev_kw"],
                "grid_kw": latest["grid_kw"],
                "soc_dt_kwh": latest["bess_soc_kwh"],
                "soc_raw_kwh": latest["soc_raw_kwh"],
                "aoi_sec": aoi_total,
            },
            self.cfg,
        )

        history = []
        for _id, _rx, _src, pj in reversed(rows):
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
            "mode": "LIVE_STREAM" if elapsed_since_rx <= 90.0 else "STALE_STREAM",
            "packet_count": len(rows),
            "latest_id": latest_id,
            "aoi_live_sec": aoi_total,
            "server_local": dt.datetime.fromtimestamp(now_epoch, tz=TZ_VN).strftime("%Y-%m-%d %H:%M:%S"),
            "latest": latest,
            "da_plan": {
                "date_str": da_plan["date_str"],
                "init_soc_kwh": da_plan["init_soc_kwh"],
                "da_solve_ms": da_plan["da_solve_ms"],
                "k_prev": da_plan["k_prev"],
            } if da_plan else None,
            "history": history,
        }

    def clear(self) -> None:
        with self.cond:
            conn = self._get_conn()
            conn.execute("DELETE FROM live_packets")
            conn.execute("DELETE FROM live_kv")
            conn.commit()
            self.seq += 1
            self.cond.notify_all()
