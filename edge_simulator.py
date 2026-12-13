"""Standalone Edge Gateway Telemetry Simulator for VinUni PV-BESS EVCS.

Streams real-time ISO-8601 (UTC+7) timestamped telemetry packets every N seconds
via HTTP POST to `/api/telemetry/ingest` (local or Render cloud URL).

Examples:
  # Stream using your real current UTC+7 clock every 5 seconds:
  python edge_simulator.py --url https://vinuni-dt-ems.onrender.com --interval 5

  # Replay Day 7 accelerated (advancing 5 min per packet):
  python edge_simulator.py --url https://vinuni-dt-ems.onrender.com --replay-day 7 --interval 3
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import sys
import time
import urllib.request

_HERE = os.path.dirname(os.path.abspath(__file__))
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)

from config import CFG
from telemetry_sim import generate_month_telemetry

TZ_VN = dt.timezone(dt.timedelta(hours=7))


def push_packet(url: str, payload: dict, api_key: str = "") -> dict:
    endpoint = url.rstrip("/") + "/api/telemetry/ingest"
    body = json.dumps(payload).encode("utf-8")
    headers = {"Content-Type": "application/json"}
    if api_key:
        headers["X-API-Key"] = api_key
    req = urllib.request.Request(endpoint, data=body, headers=headers, method="POST")
    with urllib.request.urlopen(req, timeout=25) as resp:
        return json.loads(resp.read().decode("utf-8"))


def main() -> None:
    parser = argparse.ArgumentParser(description="VinUni Edge Gateway Telemetry Simulator")
    parser.add_argument("--url", default="http://127.0.0.1:8060", help="Base URL of VinUni DT-EMS web server")
    parser.add_argument("--replay-day", type=int, default=0, help="0 = use real UTC+7 clock; 1..31 = replay that synthetic day")
    parser.add_argument("--start-minute", type=int, default=540, help="Start minute of day in replay mode")
    parser.add_argument("--interval", type=float, default=5.0, help="Seconds between packets")
    parser.add_argument("--steps", type=int, default=0, help="Number of packets (0 = infinite)")
    parser.add_argument("--api-key", default=os.environ.get("VINUNI_INGEST_KEY", ""), help="Optional X-API-Key")
    args = parser.parse_args()

    tel = generate_month_telemetry(CFG)
    soc_kwh = CFG.e_init_kwh
    minute = args.start_minute % 1440
    count = 0

    print(f"Streaming UTC+7 telemetry to {args.url}/api/telemetry/ingest every {args.interval}s (Ctrl+C to stop)...")
    while args.steps == 0 or count < args.steps:
        now_vn = dt.datetime.now(TZ_VN)
        if args.replay_day > 0:
            d_idx = max(0, min(CFG.sim_days - 1, args.replay_day - 1))
            m_idx = minute
            ts_dt = now_vn.replace(hour=m_idx // 60, minute=m_idx % 60, second=0, microsecond=0)
        else:
            d_idx = (now_vn.day - 1) % CFG.sim_days
            m_idx = now_vn.hour * 60 + now_vn.minute
            ts_dt = now_vn

        pv_kw = float(tel["pv_1m"][d_idx, m_idx])
        ev_arr = [round(float(v), 2) for v in tel["ev_chargers_1m"][d_idx, m_idx]]
        ev_tot = sum(ev_arr)
        net = pv_kw - ev_tot
        bess_kw = max(-25.0, min(25.0, -net)) if (16.0 < soc_kwh < 79.0) else 0.0
        soc_kwh = max(16.0, min(80.0, soc_kwh - bess_kw / 60.0))
        grid_kw = max(0.0, ev_tot - pv_kw - bess_kw)

        payload = {
            "timestamp": ts_dt.isoformat(),
            "source": "vinuni-edge-gateway-01",
            "pv_kw": round(pv_kw, 2),
            "ev_chargers_kw": ev_arr,
            "bess_soc_kwh": round(soc_kwh, 2),
            "bess_kw": round(bess_kw, 2),
            "grid_kw": round(grid_kw, 2),
            "soc_raw_kwh": round(soc_kwh, 2),
        }
        resp = push_packet(args.url, payload, args.api_key)
        p = resp["packet"]
        print(
            f"[{p['source_local']} | {p['tou_period']}] PV={p['pv_kw']} kW | EV={p['ev_kw']} kW | "
            f"Grid={p['grid_kw']} kW | SoC={p['bess_soc_kwh']} kWh (E_ref={p['e_ref_kwh']}) | "
            f"MPC BESS={p['mpc']['recommended_bess_kw']:+.2f} kW ({p['mpc']['solve_ms']} ms) | "
            f"AoI={p['aoi_sec_at_ingest']}s"
        )
        minute = (minute + 5) % 1440
        count += 1
        if args.steps == 0 or count < args.steps:
            time.sleep(args.interval)


if __name__ == "__main__":
    main()
