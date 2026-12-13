"""Reproducible 31-day telemetry generator and anomaly detector for VinUni pilot.

Generates August 1-31, 2026 minute-level PV potential, per-charger EV demand,
auxiliary load, and TOU tariffs calibrated to the VinUni pilot characteristics:
  - Astronomical Haurwitz clear-sky irradiance at 20.99 N, 105.95 E (UTC+7)
  - 31-day weather variability including low-PV days (Days 2 and 23) & sunny Day 7
  - 4 chargers (3x11 kW AC + 1x30 kW DC) totaling ~22,789 kWh across 31 days
  - Anomaly & telemetry-staleness detection pipeline for backend benchmarking
"""

from __future__ import annotations

import datetime as dt
import math
from typing import Dict, List

import numpy as np

try:
    from .config import CFG, VinUniStationConfig
except ImportError:
    from config import CFG, VinUniStationConfig


def solar_cos_zenith(day_of_month: int, minute_of_day: int, cfg: VinUniStationConfig = CFG) -> float:
    """Compute cosine of solar zenith angle at VinUni coordinates (UTC+7)."""
    date = dt.date(cfg.sim_year, cfg.sim_month, day_of_month)
    doy = date.timetuple().tm_yday
    lat_rad = math.radians(cfg.latitude)

    # Solar declination (Cooper's equation)
    decl_rad = math.radians(23.45 * math.sin(math.radians((360.0 / 365.0) * (284 + doy))))

    # Equation of time (minutes)
    b = math.radians((360.0 / 365.0) * (doy - 81))
    eot = 9.87 * math.sin(2 * b) - 7.53 * math.cos(b) - 1.5 * math.sin(b)

    # Local solar time
    lst_hours = (minute_of_day + 0.5) / 60.0
    lstm = 15.0 * cfg.tz_offset_hours
    tc_min = 4.0 * (cfg.longitude - lstm) + eot
    solar_time_hr = lst_hours + tc_min / 60.0
    hour_angle_rad = math.radians(15.0 * (solar_time_hr - 12.0))

    cos_z = (
        math.sin(lat_rad) * math.sin(decl_rad)
        + math.cos(lat_rad) * math.cos(decl_rad) * math.cos(hour_angle_rad)
    )
    return float(cos_z)


def haurwitz_clearsky_kw(day_of_month: int, minute_of_day: int, cfg: VinUniStationConfig = CFG) -> float:
    """Compute clear-sky PV power (kW) using Eq. (1) of Paper_CR."""
    c_t = solar_cos_zenith(day_of_month, minute_of_day, cfg)
    if c_t <= 0.01:
        return 0.0
    g_cs = 1098.0 * c_t * math.exp(-0.059 / c_t)
    p_cs = min(g_cs * cfg.pv_dc_kwp * cfg.pv_inv_eff / 1000.0, cfg.pv_dc_kwp)
    return float(p_cs)


def clearsky_profile_15m(day_of_month: int, cfg: VinUniStationConfig = CFG) -> np.ndarray:
    """Return 96-step 15-min clear-sky PV profile (kW) for a given day."""
    out = np.zeros(cfg.da_steps, dtype=float)
    for t in range(cfg.da_steps):
        vals = [haurwitz_clearsky_kw(day_of_month, t * 15 + m, cfg) for m in range(15)]
        out[t] = float(np.mean(vals))
    return out


# Calibrated daily cloud attenuation factors (Day 2 & Day 23 low-PV; Day 7 sunny)
_DAILY_CLOUD_FACTORS = np.array([
    0.72, 0.24, 0.68, 0.81, 0.66, 0.74, 0.89, 0.77, 0.62, 0.79,
    0.70, 0.56, 0.83, 0.75, 0.64, 0.80, 0.59, 0.73, 0.85, 0.69,
    0.76, 0.61, 0.27, 0.71, 0.82, 0.67, 0.78, 0.55, 0.80, 0.74, 0.72,
], dtype=float)


def generate_month_telemetry(
    cfg: VinUniStationConfig = CFG,
    seed: int = 202608,
) -> Dict[str, object]:
    """Generate 31-day minute-level telemetry dictionary for VinUni pilot.

    Returns:
      - pv_1m: shape (31, 1440) actual PV potential (kW, capped at 50 kW AC limit)
      - cs_1m: shape (31, 1440) clear-sky PV reference (kW)
      - ev_chargers_1m: shape (31, 1440, 4) EV demand per charger (kW)
      - ev_total_1m: shape (31, 1440) total EV charging demand (kW)
      - aux_1m: shape (31, 1440) auxiliary load (kW, excluded from opt balance)
      - price_1m: shape (1440,) TOU price (VND/kWh)
      - cloud_factors: shape (31,)
    """
    rng = np.random.default_rng(seed)
    n_days = cfg.sim_days
    n_mins = 1440
    n_chg = len(cfg.chargers)

    cs_1m = np.zeros((n_days, n_mins), dtype=float)
    pv_1m = np.zeros((n_days, n_mins), dtype=float)
    ev_chargers_1m = np.zeros((n_days, n_mins, n_chg), dtype=float)

    # Precompute TOU price vector for a day
    price_1m = np.array([cfg.tou_price_at_minute(m) for m in range(n_mins)], dtype=float)

    # Target monthly EV energy ~22,789.2 kWh matching Table IV footnote
    target_monthly_ev_kwh = 22789.2

    for d_idx in range(n_days):
        day_num = d_idx + 1
        date_obj = dt.date(cfg.sim_year, cfg.sim_month, day_num)
        is_weekend = date_obj.weekday() >= 5
        cloud_base = _DAILY_CLOUD_FACTORS[d_idx]

        # Smooth intraday cloud modulation (AR-smoothed random walk)
        noise = rng.normal(0.0, 0.14, size=n_mins)
        cloud_wave = np.empty(n_mins, dtype=float)
        val = cloud_base
        for m in range(n_mins):
            val = 0.96 * val + 0.04 * (cloud_base + noise[m])
            cloud_wave[m] = min(max(val, 0.08), 1.05)

        # Occasional afternoon dip except on high-sun Day 7
        if day_num != 7 and cloud_base < 0.75:
            dip_center = int(rng.integers(760, 930))
            dip_width = float(rng.uniform(35.0, 75.0))
            dip_depth = float(rng.uniform(0.18, 0.42))
            mins = np.arange(n_mins, dtype=float)
            cloud_wave *= 1.0 - dip_depth * np.exp(-0.5 * ((mins - dip_center) / dip_width) ** 2)

        for m in range(n_mins):
            cs_kw = haurwitz_clearsky_kw(day_num, m, cfg)
            cs_1m[d_idx, m] = cs_kw
            pv_1m[d_idx, m] = min(cs_kw * cloud_wave[m], cfg.pv_ac_limit_kw)

        # EV sessions across 4 chargers (3x11 kW AC + 1x30 kW DC)
        # Calibrated to ~735 kWh/day (~22,789.2 kWh over 31 days) matching VinUni/Ocean Park 1 pool
        # Total charger rating = 63 kW -> ~48.6% average daily utilization (~11.7 h/day equivalent)
        for c_idx in range(3):
            # 3x11 kW AC chargers: long resident/campus/overnight + daytime + evening sessions
            ac_blocks = [(0, 420), (430, 840), (850, 1140), (1150, 1440)]
            for b_start, b_end in ac_blocks:
                if rng.random() < (0.86 if not is_weekend else 0.78):
                    pad = 30
                    start = int(rng.integers(b_start, b_start + pad))
                    dur = int(rng.integers(210, b_end - start))
                    end = min(n_mins, start + dur)
                    power = float(rng.uniform(7.0, 9.8))
                    ev_chargers_1m[d_idx, start:end, c_idx] = np.maximum(
                        ev_chargers_1m[d_idx, start:end, c_idx], power
                    )

        # DC fast charger (30 kW): frequent fast-turnaround sessions (30 kW rating)
        dc_blocks = [
            (0, 150), (160, 310), (320, 450), (460, 590), (600, 720),
            (730, 850), (860, 980), (990, 1100), (1110, 1220), (1230, 1340), (1350, 1440),
        ]
        for b_start, b_end in dc_blocks:
            prob = 0.90 if b_start >= 980 else (0.82 if b_start >= 450 else 0.55)
            if rng.random() < prob:
                start = int(rng.integers(b_start, b_start + 15))
                max_dur = max(35, b_end - start)
                dur = int(rng.integers(min(55, max_dur - 1), max_dur))
                end = min(n_mins, start + dur)
                power = float(rng.uniform(20.0, 27.5))
                ev_chargers_1m[d_idx, start:end, 3] = np.maximum(
                    ev_chargers_1m[d_idx, start:end, 3], power
                )

    # Fine-tune scaling iteratively within charger physical ratings to hit 22,789.2 kWh
    for _ in range(15):
        raw_kwh = float(ev_chargers_1m.sum() / 60.0)
        if abs(raw_kwh - target_monthly_ev_kwh) < 1.0:
            break
        ev_chargers_1m *= target_monthly_ev_kwh / max(raw_kwh, 1e-6)
        for c_idx, chg in enumerate(cfg.chargers):
            ev_chargers_1m[:, :, c_idx] = np.clip(ev_chargers_1m[:, :, c_idx], 0.0, chg.max_kw)

    # Auxiliary station load (monitoring, lighting, cooling): ~0.8 - 1.4 kW
    aux_1m = 0.95 + 0.25 * np.sin(np.linspace(0, 2 * math.pi, n_mins))[None, :] + rng.normal(0.0, 0.05, size=(n_days, n_mins))
    aux_1m = np.clip(aux_1m, 0.6, 1.8)

    return {
        "pv_1m": pv_1m,
        "cs_1m": cs_1m,
        "ev_chargers_1m": ev_chargers_1m,
        "ev_total_1m": ev_chargers_1m.sum(axis=2),
        "aux_1m": aux_1m,
        "price_1m": price_1m,
        "cloud_factors": _DAILY_CLOUD_FACTORS.copy(),
    }


def analyze_telemetry_anomalies(snapshot: Dict[str, float], cfg: VinUniStationConfig = CFG) -> Dict[str, object]:
    """Run the DT telemetry anomaly-detection pipeline on a live or replayed snapshot.

    Detects stale telemetry (SoC drift / Age-of-Information), grid limit proximity,
    PV curtailment/clipping, and BESS reserve violations.
    """
    pv_kw = float(snapshot.get("pv_kw", 0.0))
    ev_kw = float(snapshot.get("ev_kw", 0.0))
    grid_kw = float(snapshot.get("grid_kw", 0.0))
    soc_dt_kwh = float(snapshot.get("soc_dt_kwh", cfg.e_init_kwh))
    soc_raw_kwh = float(snapshot.get("soc_raw_kwh", soc_dt_kwh))
    aoi_sec = float(snapshot.get("aoi_sec", 4.0))

    soc_drift_kwh = abs(soc_dt_kwh - soc_raw_kwh)
    soc_drift_pct = 100.0 * soc_drift_kwh / cfg.bess_capacity_kwh

    alerts: List[Dict[str, str]] = []
    if aoi_sec > 30.0:
        alerts.append({
            "code": "AOI_STALE",
            "severity": "warning",
            "message": f"Độ tuổi dữ liệu telemetry (AoI = {aoi_sec:.0f}s) vượt ngưỡng 30s.",
        })
    if soc_drift_kwh >= 5.0:
        alerts.append({
            "code": "SOC_STALE_DRIFT",
            "severity": "critical" if soc_drift_kwh >= 15.0 else "warning",
            "message": (
                f"Lệch trạng thái BESS giữa DT ({soc_dt_kwh:.1f} kWh) và telemetry thô "
                f"({soc_raw_kwh:.1f} kWh, lệch {soc_drift_pct:.1f}%). Nguy cơ tăng 19% chu kỳ pin nếu lập lịch từ telemetry cũ."
            ),
        })
    if soc_dt_kwh < cfg.total_reserve_kwh - 0.5:
        alerts.append({
            "code": "RESERVE_BREACH",
            "severity": "warning",
            "message": f"SoC ({soc_dt_kwh:.1f} kWh) dưới ngưỡng dự phòng vận hành {cfg.total_reserve_kwh:.0f} kWh (20%).",
        })
    if grid_kw > 0.85 * cfg.grid_limit_kw:
        alerts.append({
            "code": "GRID_PEAK_NEAR",
            "severity": "warning",
            "message": f"Công suất mua lưới ({grid_kw:.1f} kW) tiến sát giới hạn {cfg.grid_limit_kw:.0f} kW.",
        })
    if pv_kw > cfg.pv_ac_limit_kw - 0.5:
        alerts.append({
            "code": "PV_INVERTER_CAP",
            "severity": "info",
            "message": f"PV đang chạm ngưỡng giới hạn AC {cfg.pv_ac_limit_kw:.0f} kW.",
        })

    status = "healthy"
    if any(a["severity"] == "critical" for a in alerts):
        status = "critical"
    elif any(a["severity"] == "warning" for a in alerts):
        status = "warning"

    return {
        "status": status,
        "soc_dt_kwh": round(soc_dt_kwh, 2),
        "soc_raw_kwh": round(soc_raw_kwh, 2),
        "soc_drift_kwh": round(soc_drift_kwh, 2),
        "soc_drift_pct": round(soc_drift_pct, 2),
        "aoi_sec": round(aoi_sec, 2),
        "grid_utilization_pct": round(100.0 * grid_kw / cfg.grid_limit_kw, 1),
        "ev_load_kw": round(ev_kw, 2),
        "pv_kw": round(pv_kw, 2),
        "alerts": alerts,
    }
