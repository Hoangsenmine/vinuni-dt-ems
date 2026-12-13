"""Forecasting models from Section II-B of Digital_Twin_Framework.tex.

Implements:
  1. Day-ahead PV forecast via Haurwitz clear-sky + previous-day attenuation index k_{d-1}.
  2. Day-ahead EV demand forecast via daily-refitted recursive Ridge (alpha=1.0).
  3. Short-term 10-min persistence forecaster for PV and per-charger EV demand.
"""

from __future__ import annotations

import datetime as dt
from typing import Optional

import numpy as np
from sklearn.linear_model import Ridge

try:
    from .config import CFG, VinUniStationConfig
    from .telemetry_sim import clearsky_profile_15m
except ImportError:
    from config import CFG, VinUniStationConfig
    from telemetry_sim import clearsky_profile_15m


def downsample_1m_to_15m(arr_1m: np.ndarray) -> np.ndarray:
    """Average a 1440-minute array into 96 intervals of 15 minutes."""
    return arr_1m.reshape(96, 15).mean(axis=1)


def forecast_pv_day_ahead(
    day_of_month: int,
    prev_day_pv_15m: Optional[np.ndarray],
    prev_day_cs_15m: Optional[np.ndarray],
    cfg: VinUniStationConfig = CFG,
) -> tuple[np.ndarray, float]:
    """Forecast 96-step day-ahead PV using Eq. (2) of Paper_CR.

    Returns (pv_forecast_15m, k_prev).
    """
    cs_today = clearsky_profile_15m(day_of_month, cfg)

    if prev_day_pv_15m is None or prev_day_cs_15m is None:
        k_prev = 0.5
    else:
        mask = prev_day_cs_15m > 0.5
        if int(mask.sum()) < 4:
            k_prev = 0.5
        else:
            ratio = float(prev_day_pv_15m[mask].sum() / prev_day_cs_15m[mask].sum())
            k_prev = float(np.clip(ratio, 0.0, 1.0))

    pv_hat = np.minimum(k_prev * cs_today, cfg.pv_ac_limit_kw)
    return pv_hat, k_prev


def forecast_ev_day_ahead(
    day_of_month: int,
    history_ev_15m: Optional[np.ndarray],
    cfg: VinUniStationConfig = CFG,
) -> np.ndarray:
    """Forecast 96-step day-ahead EV demand using daily-refitted recursive Ridge (Eq. 3).

    Features: [weekday, hour_of_day, is_weekend, P_{t-1}, P_{t-96}, mean_prev_96].
    Falls back to seasonal naive (previous day or diurnal prior) when history < 2 days.
    """
    n_steps = cfg.da_steps
    if history_ev_15m is None or len(history_ev_15m) < 2 * n_steps:
        if history_ev_15m is not None and len(history_ev_15m) >= n_steps:
            return history_ev_15m[-n_steps:].copy()
        # Cold-start prior before day 2
        hours = np.arange(n_steps) * 0.25
        prior = 14.0 + 16.0 * np.exp(-0.5 * ((hours - 10.5) / 2.2) ** 2) + 22.0 * np.exp(-0.5 * ((hours - 19.2) / 1.9) ** 2)
        return prior

    # Build training samples for all available historical indices t >= 96
    hist = np.asarray(history_ev_15m, dtype=float)
    total_len = len(hist)
    n_hist_days = total_len // n_steps
    start_day_idx = max(1, day_of_month - n_hist_days)

    x_rows = []
    y_rows = []
    for idx in range(n_steps, total_len):
        rel_day = idx // n_steps
        step_in_day = idx % n_steps
        d_cal = min(cfg.sim_days, max(1, start_day_idx + rel_day))
        date_obj = dt.date(cfg.sim_year, cfg.sim_month, d_cal)
        wd = float(date_obj.weekday())
        hr = step_in_day * 0.25
        is_wk = 1.0 if wd >= 5.0 else 0.0
        lag1 = hist[idx - 1]
        lag96 = hist[idx - 96]
        mean96 = float(hist[idx - 96:idx].mean())
        x_rows.append([wd, hr, is_wk, lag1, lag96, mean96])
        y_rows.append(hist[idx])

    X = np.asarray(x_rows, dtype=float)
    y = np.asarray(y_rows, dtype=float)

    model = Ridge(alpha=1.0, fit_intercept=True)
    model.fit(X, y)

    # Recursive 96-step prediction for target day_of_month
    target_date = dt.date(cfg.sim_year, cfg.sim_month, day_of_month)
    wd_t = float(target_date.weekday())
    is_wk_t = 1.0 if wd_t >= 5.0 else 0.0

    buf = list(hist[-n_steps:])
    preds = np.zeros(n_steps, dtype=float)
    for step in range(n_steps):
        hr_t = step * 0.25
        lag1 = buf[-1]
        lag96 = buf[-n_steps]
        mean96 = float(np.mean(buf[-n_steps:]))
        feat = np.array([[wd_t, hr_t, is_wk_t, lag1, lag96, mean96]], dtype=float)
        p_hat = float(max(0.0, model.predict(feat)[0]))
        preds[step] = p_hat
        buf.append(p_hat)

    return preds


def forecast_short_term_persistence(
    pv_now_kw: float,
    ev_chargers_now_kw: np.ndarray,
    horizon: int = CFG.mpc_horizon_steps,
) -> tuple[np.ndarray, np.ndarray]:
    """Short-term 10-min persistence forecast for PV and per-charger EV demand."""
    pv_h = np.full(horizon, float(pv_now_kw), dtype=float)
    ev_h = np.repeat(np.asarray(ev_chargers_now_kw, dtype=float)[None, :], horizon, axis=0)
    return pv_h, ev_h
