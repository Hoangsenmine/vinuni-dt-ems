"""Precompute 31-day closed-loop Digital Twin simulation cache for fast dashboard load."""

from __future__ import annotations

import json
import os
import sys
import time

# Ensure parent repo root is on sys.path when executed as script
_HERE = os.path.dirname(os.path.abspath(__file__))
_ROOT = os.path.dirname(_HERE)
for _p in (_HERE, _ROOT):
    if _p not in sys.path:
        sys.path.insert(0, _p)

try:
    from vinuni_dt_web.config import CFG
    from vinuni_dt_web.ems_controller import simulate_month
    from vinuni_dt_web.telemetry_sim import generate_month_telemetry
except ImportError:
    from config import CFG
    from ems_controller import simulate_month
    from telemetry_sim import generate_month_telemetry


def main() -> None:
    t0 = time.perf_counter()
    print("Generating 31-day calibrated telemetry for VinUni pilot...")
    telemetry = generate_month_telemetry(CFG)
    print(f"Total EV energy: {telemetry['ev_total_1m'].sum() / 60.0:.2f} kWh")

    print("Running closed-loop 31-day simulation across 6 strategies (HiGHS)...")
    results = simulate_month(telemetry, CFG)

    # Also store compact per-day telemetry summary for What-If fast lookups
    payload = {
        "generated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        "summary": results["summary"],
        "highlights": results["highlights"],
        "daily_logs": results["daily_logs"],
        "paper_reference": {
            "source": "Digital_Twin_Framework.pdf (Paper_CR.zip)",
            "table_iv": {
                "No opt.": {"adj_margin_mvnd": 45.807, "margin_change_pct": 0.0, "grid_cost_mvnd": 45.350, "grid_energy_mwh": 15.98, "mean_price_vnd_kwh": 2838, "max_import_1m_kw": 73.0, "pv_curtail_kwh": 7.4, "bess_throughput_mwh": 3.44, "grid_peak_kwh": 5573.3},
                "DA-only": {"adj_margin_mvnd": 47.721, "margin_change_pct": 4.18, "grid_cost_mvnd": 43.468, "grid_energy_mwh": 16.25, "mean_price_vnd_kwh": 2676, "max_import_1m_kw": 99.6, "pv_curtail_kwh": 214.0, "bess_throughput_mwh": 4.22},
                "MPC-only": {"adj_margin_mvnd": 46.581, "margin_change_pct": 1.69, "grid_cost_mvnd": 44.576, "grid_energy_mwh": 16.22, "mean_price_vnd_kwh": 2748, "max_import_1m_kw": 109.8, "pv_curtail_kwh": 70.3, "bess_throughput_mwh": 2.60},
                "Proposed": {"adj_margin_mvnd": 47.935, "margin_change_pct": 4.64, "grid_cost_mvnd": 43.222, "grid_energy_mwh": 16.32, "mean_price_vnd_kwh": 2648, "max_import_1m_kw": 109.8, "pv_curtail_kwh": 39.9, "bess_throughput_mwh": 5.46, "grid_peak_kwh": 3530.4},
                "Proposed_Stale": {"adj_margin_mvnd": 47.827, "margin_change_pct": 4.41, "bess_throughput_mwh": 6.74},
                "Oracle": {"adj_margin_mvnd": 48.211, "margin_change_pct": 5.25, "grid_cost_mvnd": 42.946, "grid_energy_mwh": 16.25, "mean_price_vnd_kwh": 2643, "max_import_1m_kw": 109.5, "pv_curtail_kwh": 16.1, "bess_throughput_mwh": 5.63},
            },
        },
    }

    cache_dir = os.path.join(_HERE, "cache")
    os.makedirs(cache_dir, exist_ok=True)
    out_path = os.path.join(cache_dir, "month_results.json")
    with open(out_path, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False)

    elapsed = time.perf_counter() - t0
    print(f"Cache written to {out_path} ({os.path.getsize(out_path):,} bytes) in {elapsed:.2f}s")
    print("\n=== 31-DAY SUMMARY (LIVE HiGHS ENGINE) ===")
    for k, v in results["summary"].items():
        print(
            f"  {k:15s} | Margin: {v['adj_margin_mvnd']:6.3f} M VND ({v['margin_change_pct']:+5.2f}%) "
            f"| Grid: {v['grid_cost_mvnd']:6.3f} M | Peak kWh: {v['grid_peak_kwh']:7.1f} "
            f"| BESS: {v['bess_throughput_mwh']:4.2f} MWh | PVcur: {v['pv_curtail_kwh']:5.1f} kWh "
            f"| MPC p95: {v['mpc_p95_ms']:5.1f} ms"
        )
    print("Highlights:", results["highlights"])


if __name__ == "__main__":
    main()
