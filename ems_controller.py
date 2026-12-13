"""Two-timescale MILP + MPC energy management engine using HiGHS (SciPy + highspy).

Implements Section II-B and Section III of Digital_Twin_Framework.tex:
  - Layer 1: Day-ahead MILP (96 x 15 min) with binary block interlocks,
    20% reserve slack, day-end target >= 40 kWh, and clear-sky soft headroom ceiling.
  - Layer 2: Real-time rolling MPC (10 x 1 min) via a persistent highspy.Highs()
    model coupled through asymmetric soft terminal tracking penalty
    (W_- = 3835, W_+ = 1653 VND/kWh) and zero-export PV inverter limit P_n^lim.
  - Closed-loop 1-min plant simulation across all 6 strategies:
    No optimization, DA-only, MPC-only, Proposed DT-EMS, Proposed (Stale State), Oracle.
"""

from __future__ import annotations

import threading
import time
from typing import Dict, List, Optional, Tuple

import highspy
import numpy as np
from scipy import sparse
from scipy.optimize import Bounds, LinearConstraint, milp

try:
    from .config import CFG, VinUniStationConfig
    from .forecasters import (
        downsample_1m_to_15m,
        forecast_ev_day_ahead,
        forecast_pv_day_ahead,
    )
    from .telemetry_sim import clearsky_profile_15m
except ImportError:
    from config import CFG, VinUniStationConfig
    from forecasters import (
        downsample_1m_to_15m,
        forecast_ev_day_ahead,
        forecast_pv_day_ahead,
    )
    from telemetry_sim import clearsky_profile_15m


def solve_day_ahead_milp(
    pv_hat_15m: np.ndarray,
    ev_hat_15m: np.ndarray,
    cs_15m: np.ndarray,
    init_block_energies_kwh: Tuple[float, float],
    cfg: VinUniStationConfig = CFG,
    demand_charge_vnd_per_kw: float = 0.0,
    degradation_vnd_per_kwh: float = 0.0,
) -> Dict[str, object]:
    """Solve the 96-step (15-min) Day-Ahead MILP using scipy.optimize.milp (HiGHS)."""
    t0 = time.perf_counter()
    T = cfg.da_steps
    dt_h = cfg.da_dt_hours
    n_b = cfg.bess_blocks

    off_pg = 0
    off_pcur = T
    off_pun = 2 * T
    off_xi = 3 * T
    off_pch = 4 * T          # b*T + t
    off_pdch = 6 * T         # b*T + t
    off_e = 8 * T            # b*T + t
    off_sig = 10 * T         # b*T + t
    off_z = 12 * T           # b*T + t
    idx_peak = 14 * T
    n_vars = 14 * T + 1

    prices_15m = np.array([cfg.tou_price_at_minute(t * 15) for t in range(T)], dtype=float)
    c_h = float(prices_15m.mean())

    c = np.zeros(n_vars, dtype=float)
    c[off_pg:off_pg + T] = prices_15m * dt_h
    c[off_pun:off_pun + T] = (cfg.ev_service_tariff_vnd + cfg.c_unmet_vnd) * dt_h
    c[off_xi:off_xi + T] = c_h
    c[off_sig:off_sig + n_b * T] = cfg.c_reserve_vnd
    if degradation_vnd_per_kwh > 0.0:
        c[off_pch:off_pch + n_b * T] = degradation_vnd_per_kwh * dt_h
        c[off_pdch:off_pdch + n_b * T] = degradation_vnd_per_kwh * dt_h
    if demand_charge_vnd_per_kw > 0.0:
        c[idx_peak] = demand_charge_vnd_per_kw / 30.0

    lb = np.zeros(n_vars, dtype=float)
    ub = np.full(n_vars, np.inf, dtype=float)
    ub[off_pg:off_pg + T] = cfg.grid_limit_kw
    ub[off_pcur:off_pcur + T] = np.maximum(0.0, pv_hat_15m)
    ub[off_pun:off_pun + T] = np.maximum(0.0, ev_hat_15m)
    ub[off_pch:off_pch + n_b * T] = cfg.bess_block_pmax_da_kw
    ub[off_pdch:off_pdch + n_b * T] = cfg.bess_block_pmax_da_kw
    ub[off_e:off_e + n_b * T] = cfg.bess_block_cap_kwh
    ub[off_z:off_z + n_b * T] = 1.0
    ub[idx_peak] = cfg.grid_limit_kw

    integrality = np.zeros(n_vars, dtype=int)
    integrality[off_z:off_z + n_b * T] = 1

    e0_total = float(sum(init_block_energies_kwh))
    kappa = dt_h * cfg.bess_pack_nameplate_kw / cfg.eta_dch
    nu = (cs_15m - ev_hat_15m) * dt_h
    c_ceil = np.zeros(T, dtype=float)
    for t in range(T):
        if t == T - 1:
            s_t = 0.0
        else:
            cum = np.cumsum(nu[t + 1:])
            s_t = float(max(0.0, np.max(cum)))
        c_ceil[t] = max(cfg.e_target_kwh, cfg.bess_capacity_kwh - s_t, e0_total - kappa * (t + 1))

    r_idx: List[int] = []
    c_idx: List[int] = []
    vals: List[float] = []
    lbs: List[float] = []
    ubs: List[float] = []

    def add_row(entries: List[Tuple[int, float]], lo: float, hi: float) -> None:
        row_id = len(lbs)
        for col, val in entries:
            r_idx.append(row_id)
            c_idx.append(col)
            vals.append(val)
        lbs.append(lo)
        ubs.append(hi)

    # 1. Power balance Eq. (5a)
    for t in range(T):
        ents = [
            (off_pg + t, 1.0),
            (off_pcur + t, -1.0),
            (off_pun + t, 1.0),
        ]
        for b in range(n_b):
            ents.append((off_pdch + b * T + t, 1.0))
            ents.append((off_pch + b * T + t, -1.0))
        rhs = float(ev_hat_15m[t] - pv_hat_15m[t])
        add_row(ents, rhs, rhs)

    # 2. Battery dynamics Eq. (5b)
    for b in range(n_b):
        e_prev = float(init_block_energies_kwh[b])
        for t in range(T):
            ents = [
                (off_e + b * T + t, 1.0),
                (off_pch + b * T + t, -dt_h * cfg.eta_ch),
                (off_pdch + b * T + t, dt_h / cfg.eta_dch),
            ]
            if t == 0:
                add_row(ents, e_prev, e_prev)
            else:
                ents.append((off_e + b * T + t - 1, -1.0))
                add_row(ents, 0.0, 0.0)

    # 3. Reserve constraint Eq. (6a)
    for b in range(n_b):
        for t in range(T):
            add_row([(off_e + b * T + t, 1.0), (off_sig + b * T + t, 1.0)], cfg.block_reserve_kwh, np.inf)

    # 4. Binary charge/discharge interlock Eq. (6b)
    pmax_da = cfg.bess_block_pmax_da_kw
    for b in range(n_b):
        for t in range(T):
            add_row([(off_pch + b * T + t, 1.0), (off_z + b * T + t, -pmax_da)], -np.inf, 0.0)
            add_row([(off_pdch + b * T + t, 1.0), (off_z + b * T + t, pmax_da)], -np.inf, pmax_da)

    # 5. Terminal target Eq. (6c)
    add_row([(off_e + b * T + (T - 1), 1.0) for b in range(n_b)], cfg.e_target_kwh, np.inf)

    # 6. Soft headroom ceiling Eq. (7a)
    for t in range(T):
        ents = [(off_e + b * T + t, 1.0) for b in range(n_b)] + [(off_xi + t, -1.0)]
        add_row(ents, -np.inf, float(c_ceil[t]))

    # 7. Optional peak tracking
    if demand_charge_vnd_per_kw > 0.0:
        for t in range(T):
            add_row([(off_pg + t, 1.0), (idx_peak, -1.0)], -np.inf, 0.0)

    A = sparse.csc_matrix((vals, (r_idx, c_idx)), shape=(len(lbs), n_vars))
    res = milp(
        c=c,
        integrality=integrality,
        bounds=Bounds(lb, ub),
        constraints=LinearConstraint(A, np.asarray(lbs), np.asarray(ubs)),
        options={"mip_rel_gap": cfg.mip_rel_gap, "time_limit": cfg.solve_limit_sec},
    )
    solve_ms = (time.perf_counter() - t0) * 1000.0
    if not res.success:
        raise RuntimeError(f"Day-ahead MILP failed: {res.message}")

    x = res.x
    p_g = x[off_pg:off_pg + T]
    p_cur = x[off_pcur:off_pcur + T]
    p_un = x[off_pun:off_pun + T]
    p_ch = x[off_pch:off_pch + n_b * T].reshape(n_b, T)
    p_dch = x[off_pdch:off_pdch + n_b * T].reshape(n_b, T)
    e_b = x[off_e:off_e + n_b * T].reshape(n_b, T)
    e_total_15m = e_b.sum(axis=0)

    xp = np.arange(T + 1, dtype=float) * 15.0
    fp = np.concatenate([[e0_total], e_total_15m])
    e_ref_1m = np.interp(np.arange(1, 1441, dtype=float), xp, fp)

    return {
        "p_g_15m": p_g,
        "p_cur_15m": p_cur,
        "p_un_15m": p_un,
        "p_ch_15m": p_ch.sum(axis=0),
        "p_dch_15m": p_dch.sum(axis=0),
        "e_total_15m": e_total_15m,
        "e_ref_1m": e_ref_1m,
        "c_ceil_15m": c_ceil,
        "solve_ms": solve_ms,
        "status": int(res.status),
    }


class _PersistentMPCSolver:
    """Persistent highspy.Highs LP solver for 10-step (10 x 1 min) MPC.

    Constructs the sparse constraint topology once and updates only row bounds,
    column bounds, and cost coefficients at each minute step.
    """

    def __init__(self, cfg: VinUniStationConfig = CFG) -> None:
        self.cfg = cfg
        self.H = cfg.mpc_horizon_steps
        self.dt_h = cfg.mpc_dt_hours
        self.n_b = cfg.bess_blocks
        self.n_c = len(cfg.chargers)

        H, n_b, n_c = self.H, self.n_b, self.n_c
        self.off_pg = 0
        self.off_pcur = H
        self.off_q = 2 * H
        self.off_pch = self.off_q + n_c * H
        self.off_pdch = self.off_pch + n_b * H
        self.off_e = self.off_pdch + n_b * H
        self.off_sig = self.off_e + n_b * H
        self.off_o = self.off_sig + n_b * H
        self.idx_splus = self.off_o + n_c * H
        self.idx_sminus = self.idx_splus + 1
        self.idx_peak = self.idx_splus + 2
        self.n_vars = self.idx_peak + 1

        # Build base cost & bounds
        c = np.zeros(self.n_vars, dtype=float)
        c[self.off_pcur:self.off_pcur + H] = cfg.w_curtail_vnd * self.dt_h
        c[self.off_q:self.off_q + n_c * H] = -(cfg.ev_service_tariff_vnd + cfg.w_backlog_vnd) * self.dt_h
        c[self.off_sig:self.off_sig + n_b * H] = cfg.w_reserve_vnd
        c[self.off_o:self.off_o + n_c * H] = cfg.w_overflow_vnd
        c[self.idx_splus] = cfg.w_excess_vnd
        c[self.idx_sminus] = cfg.w_shortfall_vnd

        lb = np.zeros(self.n_vars, dtype=float)
        ub = np.full(self.n_vars, highspy.kHighsInf, dtype=float)
        ub[self.off_pg:self.off_pg + H] = cfg.grid_limit_kw
        for chg_idx, chg in enumerate(cfg.chargers):
            ub[self.off_q + chg_idx * H:self.off_q + (chg_idx + 1) * H] = chg.max_kw
        ub[self.off_pch:self.off_pch + n_b * H] = cfg.bess_block_pmax_rt_kw
        ub[self.off_pdch:self.off_pdch + n_b * H] = cfg.bess_block_pmax_rt_kw
        ub[self.off_e:self.off_e + n_b * H] = cfg.bess_block_cap_kwh
        ub[self.idx_peak] = cfg.grid_limit_kw

        r_idx: List[int] = []
        c_idx: List[int] = []
        vals: List[float] = []
        row_lb: List[float] = []
        row_ub: List[float] = []

        def add_row(entries: List[Tuple[int, float]], lo: float, hi: float) -> int:
            rid = len(row_lb)
            for col, val in entries:
                r_idx.append(rid)
                c_idx.append(col)
                vals.append(val)
            row_lb.append(lo)
            row_ub.append(hi)
            return rid

        # Rows 0..H-1: power balance
        self.row_balance = []
        for k in range(H):
            ents = [(self.off_pg + k, 1.0), (self.off_pcur + k, -1.0)]
            for chg_idx in range(n_c):
                ents.append((self.off_q + chg_idx * H + k, -1.0))
            for b in range(n_b):
                ents.append((self.off_pdch + b * H + k, 1.0))
                ents.append((self.off_pch + b * H + k, -1.0))
            self.row_balance.append(add_row(ents, 0.0, 0.0))

        # Rows for battery dynamics; store k==0 row indices per block
        self.row_bat_init = []
        for b in range(n_b):
            for k in range(H):
                ents = [
                    (self.off_e + b * H + k, 1.0),
                    (self.off_pch + b * H + k, -self.dt_h * cfg.eta_ch),
                    (self.off_pdch + b * H + k, self.dt_h / cfg.eta_dch),
                ]
                if k == 0:
                    self.row_bat_init.append(add_row(ents, 0.0, 0.0))
                else:
                    ents.append((self.off_e + b * H + k - 1, -1.0))
                    add_row(ents, 0.0, 0.0)

        # Terminal soft tracking row
        term_ents = [(self.off_e + b * H + (H - 1), 1.0) for b in range(n_b)]
        term_ents.extend([(self.idx_splus, -1.0), (self.idx_sminus, 1.0)])
        self.row_term = add_row(term_ents, 0.0, 0.0)

        # Reserve rows (static)
        for b in range(n_b):
            for k in range(H):
                add_row(
                    [(self.off_e + b * H + k, -1.0), (self.off_sig + b * H + k, -1.0)],
                    -highspy.kHighsInf,
                    -cfg.block_reserve_kwh,
                )

        # Charger backlog rows (update upper bound per step)
        self.row_backlog = []
        for chg_idx in range(n_c):
            for k in range(H):
                ents = [(self.off_q + chg_idx * H + j, -self.dt_h) for j in range(k + 1)]
                ents.append((self.off_o + chg_idx * H + k, -1.0))
                self.row_backlog.append(add_row(ents, -highspy.kHighsInf, 0.0))

        # Peak tracking rows (static)
        for k in range(H):
            add_row([(self.off_pg + k, 1.0), (self.idx_peak, -1.0)], -highspy.kHighsInf, 0.0)

        self.n_rows = len(row_lb)
        csc = sparse.csc_matrix((vals, (r_idx, c_idx)), shape=(self.n_rows, self.n_vars))

        self.h = highspy.Highs()
        self.h.setOptionValue("output_flag", False)
        self.h.setOptionValue("threads", 1)

        lp = highspy.HighsLp()
        lp.num_col_ = self.n_vars
        lp.num_row_ = self.n_rows
        lp.col_cost_ = c
        lp.col_lower_ = lb
        lp.col_upper_ = ub
        lp.row_lower_ = np.asarray(row_lb, dtype=float)
        lp.row_upper_ = np.asarray(row_ub, dtype=float)
        lp.a_matrix_.format_ = highspy.MatrixFormat.kColwise
        lp.a_matrix_.start_ = csc.indptr.astype(np.int32)
        lp.a_matrix_.index_ = csc.indices.astype(np.int32)
        lp.a_matrix_.value_ = csc.data.astype(np.float64)
        self.h.passModel(lp)

        self._pcur_cols = np.arange(self.off_pcur, self.off_pcur + H, dtype=np.int32)
        self._pcur_lb = np.zeros(H, dtype=float)
        self._q_cols = np.arange(self.off_q, self.off_q + n_c * H, dtype=np.int32)
        self._q_lb = np.zeros(n_c * H, dtype=float)
        self._pg_cols = np.arange(self.off_pg, self.off_pg + H, dtype=np.int32)
        self._bess_cols = np.arange(self.off_pch, self.off_pch + 2 * n_b * H, dtype=np.int32)
        self._peak_col = np.array([self.idx_peak], dtype=np.int32)

        self._update_rows = np.array(
            self.row_balance + self.row_bat_init + [self.row_term] + self.row_backlog,
            dtype=np.int32,
        )
        self._lock = threading.Lock()

    def solve(
        self,
        minute_of_day: int,
        pv_now_kw: float,
        ev_chargers_now_kw: np.ndarray,
        block_energies_kwh: Tuple[float, float],
        e_ref_target_kwh: float,
        demand_charge_vnd_per_kw: float = 0.0,
        degradation_vnd_per_kwh: float = 0.0,
    ) -> Dict[str, object]:
        t0 = time.perf_counter()
        H, n_b, n_c, dt_h = self.H, self.n_b, self.n_c, self.dt_h
        cfg = self.cfg

        with self._lock:
            # Update costs
            prices = np.array([cfg.tou_price_at_minute(minute_of_day + k) for k in range(H)], dtype=float)
            self.h.changeColsCost(H, self._pg_cols, prices * dt_h)
            bess_cost = np.full(2 * n_b * H, degradation_vnd_per_kwh * dt_h, dtype=float)
            self.h.changeColsCost(2 * n_b * H, self._bess_cols, bess_cost)
            peak_cost = np.array([(demand_charge_vnd_per_kw / 30.0) * (H / 1440.0)], dtype=float)
            self.h.changeColsCost(1, self._peak_col, peak_cost)

            # Update P_cur upper bounds to pv_now_kw
            pv_ub = np.full(H, max(0.0, float(pv_now_kw)), dtype=float)
            self.h.changeColsBounds(H, self._pcur_cols, self._pcur_lb, pv_ub)

            # Update charger setpoint upper bounds q[c,k] <= min(chg.max_kw, ev_now_c) so B_{c,k} >= 0
            q_ub = np.empty(n_c * H, dtype=float)
            for chg_idx, chg in enumerate(cfg.chargers):
                cap = min(chg.max_kw, max(0.0, float(ev_chargers_now_kw[chg_idx])))
                q_ub[chg_idx * H:(chg_idx + 1) * H] = cap
            self.h.changeColsBounds(n_c * H, self._q_cols, self._q_lb, q_ub)

            # Update row bounds for balance, bat_init, term, backlog
            n_bal = H
            n_bat = n_b
            n_bl = n_c * H
            tot_r = n_bal + n_bat + 1 + n_bl
            r_lb = np.empty(tot_r, dtype=float)
            r_ub = np.empty(tot_r, dtype=float)

            # balance
            r_lb[:n_bal] = -float(pv_now_kw)
            r_ub[:n_bal] = -float(pv_now_kw)

            # bat init
            r_lb[n_bal:n_bal + n_bat] = block_energies_kwh
            r_ub[n_bal:n_bal + n_bat] = block_energies_kwh

            # terminal anchor
            r_lb[n_bal + n_bat] = float(e_ref_target_kwh)
            r_ub[n_bal + n_bat] = float(e_ref_target_kwh)

            # backlog
            idx0 = n_bal + n_bat + 1
            r_lb[idx0:] = -highspy.kHighsInf
            k_arr = np.arange(1, H + 1, dtype=float) * dt_h
            bl_ub = -np.outer(np.asarray(ev_chargers_now_kw, dtype=float), k_arr).ravel()
            r_ub[idx0:] = bl_ub

            self.h.changeRowsBounds(tot_r, self._update_rows, r_lb, r_ub)
            self.h.run()

            sol = np.asarray(self.h.getSolution().col_value, dtype=float)

        p_ch_0 = np.array([sol[self.off_pch + b * H] for b in range(n_b)], dtype=float)
        p_dch_0 = np.array([sol[self.off_pdch + b * H] for b in range(n_b)], dtype=float)
        q_0 = np.array([sol[self.off_q + c_i * H] for c_i in range(n_c)], dtype=float)

        # Clean any tiny solver numerical residual between charge & discharge
        for b in range(n_b):
            if p_ch_0[b] > 1e-4 and p_dch_0[b] > 1e-4:
                if p_ch_0[b] >= p_dch_0[b]:
                    p_ch_0[b] -= p_dch_0[b]
                    p_dch_0[b] = 0.0
                else:
                    p_dch_0[b] -= p_ch_0[b]
                    p_ch_0[b] = 0.0

        solve_ms = (time.perf_counter() - t0) * 1000.0
        e_total_now = float(sum(block_energies_kwh))
        p_acc = min(
            cfg.bess_pack_nameplate_kw,
            max(cfg.bess_capacity_kwh - e_total_now, 0.0) / (dt_h * cfg.eta_ch),
        )
        pv_lim_kw = max(0.0, float(q_0.sum()) + p_acc - float(p_dch_0.sum()))

        return {
            "p_g_kw": float(sol[self.off_pg]),
            "p_cur_kw": float(sol[self.off_pcur]),
            "q_chargers_kw": q_0,
            "p_ch_blocks_kw": p_ch_0,
            "p_dch_blocks_kw": p_dch_0,
            "pv_lim_kw": float(pv_lim_kw),
            "solve_ms": solve_ms,
        }


_DEFAULT_MPC_SOLVER: Optional[_PersistentMPCSolver] = None
_MPC_INIT_LOCK = threading.Lock()


def _get_mpc_solver(cfg: VinUniStationConfig = CFG) -> _PersistentMPCSolver:
    global _DEFAULT_MPC_SOLVER
    if cfg is CFG:
        with _MPC_INIT_LOCK:
            if _DEFAULT_MPC_SOLVER is None:
                _DEFAULT_MPC_SOLVER = _PersistentMPCSolver(cfg)
            return _DEFAULT_MPC_SOLVER
    return _PersistentMPCSolver(cfg)


def solve_realtime_mpc_step(
    minute_of_day: int,
    pv_now_kw: float,
    ev_chargers_now_kw: np.ndarray,
    block_energies_kwh: Tuple[float, float],
    e_ref_target_kwh: float,
    cfg: VinUniStationConfig = CFG,
    demand_charge_vnd_per_kw: float = 0.0,
    degradation_vnd_per_kwh: float = 0.0,
) -> Dict[str, object]:
    """Solve one 10-step (10 x 1 min) MPC problem using persistent HiGHS LP."""
    solver = _get_mpc_solver(cfg)
    return solver.solve(
        minute_of_day=minute_of_day,
        pv_now_kw=pv_now_kw,
        ev_chargers_now_kw=ev_chargers_now_kw,
        block_energies_kwh=block_energies_kwh,
        e_ref_target_kwh=e_ref_target_kwh,
        demand_charge_vnd_per_kw=demand_charge_vnd_per_kw,
        degradation_vnd_per_kwh=degradation_vnd_per_kwh,
    )


def _apply_plant_step(
    pv_avail_kw: float,
    ev_req_kw: np.ndarray,
    q_cmd_kw: np.ndarray,
    p_ch_cmd: np.ndarray,
    p_dch_cmd: np.ndarray,
    block_e: np.ndarray,
    cfg: VinUniStationConfig,
) -> Dict[str, object]:
    """Advance physical BESS energy & compute exact grid accounting for 1 minute."""
    dt_h = cfg.mpc_dt_hours
    n_b = cfg.bess_blocks

    p_ch = np.zeros(n_b, dtype=float)
    p_dch = np.zeros(n_b, dtype=float)
    new_e = np.zeros(n_b, dtype=float)

    for b in range(n_b):
        ch = min(max(0.0, float(p_ch_cmd[b])), cfg.bess_block_pmax_rt_kw)
        dch = min(max(0.0, float(p_dch_cmd[b])), cfg.bess_block_pmax_rt_kw)
        if ch > 1e-6 and dch > 1e-6:
            if ch >= dch:
                ch, dch = ch - dch, 0.0
            else:
                dch, ch = dch - ch, 0.0

        max_ch_by_cap = max(0.0, cfg.bess_block_cap_kwh - block_e[b]) / (dt_h * cfg.eta_ch)
        max_dch_by_cap = max(0.0, block_e[b]) * cfg.eta_dch / dt_h
        ch = min(ch, max_ch_by_cap)
        dch = min(dch, max_dch_by_cap)

        p_ch[b] = ch
        p_dch[b] = dch
        new_e[b] = float(np.clip(
            block_e[b] + dt_h * (cfg.eta_ch * ch - dch / cfg.eta_dch),
            0.0,
            cfg.bess_block_cap_kwh,
        ))

    ev_served = np.minimum(np.maximum(0.0, q_cmd_kw), ev_req_kw)
    net_load = float(ev_served.sum()) + float(p_ch.sum() - p_dch.sum())
    if pv_avail_kw > max(0.0, net_load):
        pv_used = max(0.0, net_load)
        pv_cur = pv_avail_kw - pv_used
        p_grid = 0.0
    else:
        pv_used = pv_avail_kw
        pv_cur = 0.0
        p_grid = max(0.0, net_load - pv_used)

    return {
        "new_e": new_e,
        "p_ch": float(p_ch.sum()),
        "p_dch": float(p_dch.sum()),
        "p_grid": float(p_grid),
        "pv_used": float(pv_used),
        "pv_cur": float(pv_cur),
        "ev_served_total": float(ev_served.sum()),
    }


def _reactive_dispatch_step(
    pv_avail_kw: float,
    ev_req_total_kw: float,
    block_e: np.ndarray,
    minute_of_day: int,
    cfg: VinUniStationConfig,
) -> Tuple[np.ndarray, np.ndarray]:
    """Reactive baseline ('No optimization')."""
    dt_h = cfg.mpc_dt_hours
    e_total = float(block_e.sum())
    net = pv_avail_kw - ev_req_total_kw
    p_ch = np.zeros(cfg.bess_blocks, dtype=float)
    p_dch = np.zeros(cfg.bess_blocks, dtype=float)

    if minute_of_day >= 1320:
        diff = cfg.e_target_kwh - e_total
        p_req = diff / (max(1, 1440 - minute_of_day) * dt_h)
        if p_req >= 0:
            p_tot = min(p_req / cfg.eta_ch, cfg.bess_pack_nameplate_kw)
            p_ch[:] = p_tot / cfg.bess_blocks
        else:
            p_tot = min(-p_req * cfg.eta_dch, cfg.bess_pack_nameplate_kw)
            p_dch[:] = p_tot / cfg.bess_blocks
        return p_ch, p_dch

    if net > 0.0:
        p_tot = min(net, cfg.bess_pack_nameplate_kw)
        p_ch[:] = p_tot / cfg.bess_blocks
    elif net < 0.0:
        avail_e = max(0.0, e_total - cfg.total_reserve_kwh)
        max_p = avail_e * cfg.eta_dch / dt_h
        p_tot = min(-net, cfg.bess_pack_nameplate_kw, max_p)
        p_dch[:] = p_tot / cfg.bess_blocks

    return p_ch, p_dch


def simulate_day_closed_loop(
    strategy: str,
    day_of_month: int,
    pv_1m: np.ndarray,
    ev_chargers_1m: np.ndarray,
    cs_15m: np.ndarray,
    price_1m: np.ndarray,
    init_block_energies_kwh: Tuple[float, float],
    pv_hat_15m: Optional[np.ndarray] = None,
    ev_hat_15m: Optional[np.ndarray] = None,
    cfg: VinUniStationConfig = CFG,
    demand_charge_vnd_per_kw: float = 0.0,
    degradation_vnd_per_kwh: float = 0.0,
    planner_init_kwh: Optional[float] = None,
) -> Dict[str, object]:
    """Run 1,440-minute closed-loop simulation for a single day & strategy."""
    n_mins = 1440
    dt_h = cfg.mpc_dt_hours
    ev_total_1m = ev_chargers_1m.sum(axis=1)

    block_e = np.array(init_block_energies_kwh, dtype=float)
    e_start = float(block_e.sum())

    da_info = None
    da_solve_ms = 0.0
    if strategy in ("Proposed", "Proposed_Stale", "Oracle", "DA-only"):
        if strategy == "Oracle":
            pv_plan = downsample_1m_to_15m(pv_1m)
            ev_plan = downsample_1m_to_15m(ev_total_1m)
        else:
            assert pv_hat_15m is not None and ev_hat_15m is not None
            pv_plan = pv_hat_15m
            ev_plan = ev_hat_15m

        if strategy == "Proposed_Stale":
            stale_val = cfg.stale_telemetry_kwh if planner_init_kwh is None else float(planner_init_kwh)
            plan_init = (stale_val / 2.0, stale_val / 2.0)
        elif planner_init_kwh is not None:
            plan_init = (float(planner_init_kwh) / 2.0, float(planner_init_kwh) / 2.0)
        else:
            plan_init = (float(block_e[0]), float(block_e[1]))

        da_info = solve_day_ahead_milp(
            pv_hat_15m=pv_plan,
            ev_hat_15m=ev_plan,
            cs_15m=cs_15m,
            init_block_energies_kwh=plan_init,
            cfg=cfg,
            demand_charge_vnd_per_kw=demand_charge_vnd_per_kw,
            degradation_vnd_per_kwh=degradation_vnd_per_kwh,
        )
        e_ref_1m = da_info["e_ref_1m"]
        da_solve_ms = float(da_info["solve_ms"])
    else:
        e_ref_1m = np.full(n_mins, cfg.e_target_kwh, dtype=float)

    p_grid_1m = np.zeros(n_mins, dtype=float)
    p_ch_1m = np.zeros(n_mins, dtype=float)
    p_dch_1m = np.zeros(n_mins, dtype=float)
    p_cur_1m = np.zeros(n_mins, dtype=float)
    pv_used_1m = np.zeros(n_mins, dtype=float)
    ev_served_1m = np.zeros(n_mins, dtype=float)
    soc_1m = np.zeros(n_mins, dtype=float)
    pv_lim_1m = np.full(n_mins, cfg.pv_ac_limit_kw, dtype=float)
    mpc_ms_list: List[float] = []

    mpc_solver = _get_mpc_solver(cfg) if strategy in ("Proposed", "Proposed_Stale", "MPC-only", "Oracle") else None

    for m in range(n_mins):
        pv_avail = float(pv_1m[m])
        ev_req = ev_chargers_1m[m]

        if strategy == "No opt.":
            p_ch_cmd, p_dch_cmd = _reactive_dispatch_step(
                pv_avail, float(ev_req.sum()), block_e, m, cfg
            )
            q_cmd = ev_req.copy()
        elif strategy == "DA-only":
            t15 = m // 15
            net_da_bess = float(da_info["p_ch_15m"][t15] - da_info["p_dch_15m"][t15])
            surplus = max(0.0, pv_avail - float(ev_req.sum()))
            if net_da_bess >= 0:
                p_ch_cmd = np.full(cfg.bess_blocks, max(net_da_bess, surplus) / cfg.bess_blocks)
                p_dch_cmd = np.zeros(cfg.bess_blocks)
            else:
                if surplus > 0:
                    p_ch_cmd = np.full(cfg.bess_blocks, surplus / cfg.bess_blocks)
                    p_dch_cmd = np.zeros(cfg.bess_blocks)
                else:
                    p_ch_cmd = np.zeros(cfg.bess_blocks)
                    p_dch_cmd = np.full(cfg.bess_blocks, (-net_da_bess) / cfg.bess_blocks)
            q_cmd = ev_req.copy()
        else:
            target_idx = min(n_mins - 1, m + cfg.mpc_horizon_steps - 1)
            e_ref_target = float(e_ref_1m[target_idx])
            step_res = mpc_solver.solve(
                minute_of_day=m,
                pv_now_kw=pv_avail,
                ev_chargers_now_kw=ev_req,
                block_energies_kwh=(float(block_e[0]), float(block_e[1])),
                e_ref_target_kwh=e_ref_target,
                demand_charge_vnd_per_kw=demand_charge_vnd_per_kw,
                degradation_vnd_per_kwh=degradation_vnd_per_kwh,
            )
            p_ch_cmd = step_res["p_ch_blocks_kw"]
            p_dch_cmd = step_res["p_dch_blocks_kw"]
            q_cmd = step_res["q_chargers_kw"]
            pv_lim_1m[m] = float(step_res["pv_lim_kw"])
            mpc_ms_list.append(float(step_res["solve_ms"]))

        out = _apply_plant_step(pv_avail, ev_req, q_cmd, p_ch_cmd, p_dch_cmd, block_e, cfg)
        block_e = out["new_e"]
        p_grid_1m[m] = out["p_grid"]
        p_ch_1m[m] = out["p_ch"]
        p_dch_1m[m] = out["p_dch"]
        p_cur_1m[m] = out["pv_cur"]
        pv_used_1m[m] = out["pv_used"]
        ev_served_1m[m] = out["ev_served_total"]
        soc_1m[m] = float(block_e.sum())

    e_end = float(block_e.sum())

    ev_rev_vnd = float((ev_served_1m * dt_h).sum() * cfg.ev_service_tariff_vnd)
    grid_cost_vnd = float((p_grid_1m * price_1m * dt_h).sum())
    raw_margin_vnd = ev_rev_vnd - grid_cost_vnd
    adj_margin_vnd = raw_margin_vnd + (e_end - e_start) * cfg.refill_price_vnd

    off_mask = np.array([cfg.tou_period_at_minute(m) == "offpeak" for m in range(n_mins)])
    norm_mask = np.array([cfg.tou_period_at_minute(m) == "normal" for m in range(n_mins)])
    peak_mask = np.array([cfg.tou_period_at_minute(m) == "peak" for m in range(n_mins)])

    grid_off_kwh = float((p_grid_1m[off_mask] * dt_h).sum())
    grid_norm_kwh = float((p_grid_1m[norm_mask] * dt_h).sum())
    grid_peak_kwh = float((p_grid_1m[peak_mask] * dt_h).sum())
    grid_total_kwh = grid_off_kwh + grid_norm_kwh + grid_peak_kwh

    p_grid_15m = downsample_1m_to_15m(p_grid_1m)
    throughput_kwh = float(((p_ch_1m + p_dch_1m) * dt_h).sum())
    pv_cur_kwh = float((p_cur_1m * dt_h).sum())
    ev_kwh = float((ev_served_1m * dt_h).sum())

    return {
        "day": day_of_month,
        "strategy": strategy,
        "end_block_energies": (float(block_e[0]), float(block_e[1])),
        "e_start_kwh": round(e_start, 3),
        "e_end_kwh": round(e_end, 3),
        "ev_revenue_vnd": round(ev_rev_vnd, 2),
        "grid_cost_vnd": round(grid_cost_vnd, 2),
        "raw_margin_vnd": round(raw_margin_vnd, 2),
        "adj_margin_vnd": round(adj_margin_vnd, 2),
        "grid_total_kwh": round(grid_total_kwh, 3),
        "grid_offpeak_kwh": round(grid_off_kwh, 3),
        "grid_normal_kwh": round(grid_norm_kwh, 3),
        "grid_peak_kwh": round(grid_peak_kwh, 3),
        "max_import_1m_kw": round(float(p_grid_1m.max()), 2),
        "max_import_15m_kw": round(float(p_grid_15m.max()), 2),
        "pv_curtail_kwh": round(pv_cur_kwh, 3),
        "bess_throughput_kwh": round(throughput_kwh, 3),
        "ev_delivered_kwh": round(ev_kwh, 3),
        "da_solve_ms": round(da_solve_ms, 2),
        "mpc_mean_ms": round(float(np.mean(mpc_ms_list)) if mpc_ms_list else 0.0, 2),
        "mpc_p95_ms": round(float(np.percentile(mpc_ms_list, 95)) if mpc_ms_list else 0.0, 2),
        "mpc_max_ms": round(float(np.max(mpc_ms_list)) if mpc_ms_list else 0.0, 2),
        "series_15m": {
            "grid_kw": [round(v, 2) for v in p_grid_15m.tolist()],
            "pv_used_kw": [round(v, 2) for v in downsample_1m_to_15m(pv_used_1m).tolist()],
            "pv_avail_kw": [round(v, 2) for v in downsample_1m_to_15m(pv_1m).tolist()],
            "pv_curtail_kw": [round(v, 2) for v in downsample_1m_to_15m(p_cur_1m).tolist()],
            "bess_ch_kw": [round(v, 2) for v in downsample_1m_to_15m(p_ch_1m).tolist()],
            "bess_dch_kw": [round(v, 2) for v in downsample_1m_to_15m(p_dch_1m).tolist()],
            "ev_kw": [round(v, 2) for v in downsample_1m_to_15m(ev_served_1m).tolist()],
            "soc_kwh": [round(v, 2) for v in soc_1m[14::15].tolist()],
            "soc_pct": [round(100.0 * v / cfg.bess_capacity_kwh, 1) for v in soc_1m[14::15].tolist()],
            "e_ref_kwh": [round(v, 2) for v in e_ref_1m[14::15].tolist()],
            "pv_lim_kw": [round(v, 2) for v in downsample_1m_to_15m(pv_lim_1m).tolist()],
            "tou_vnd": [round(cfg.tou_price_at_minute(t * 15), 0) for t in range(96)],
        },
    }


def simulate_month(telemetry: Dict[str, object], cfg: VinUniStationConfig = CFG) -> Dict[str, object]:
    """Run all 31 days across all 6 comparison strategies and aggregate KPIs."""
    pv_all = telemetry["pv_1m"]
    ev_chg_all = telemetry["ev_chargers_1m"]
    ev_tot_all = telemetry["ev_total_1m"]
    price_1m = telemetry["price_1m"]

    strategies = ["No opt.", "DA-only", "MPC-only", "Proposed", "Proposed_Stale", "Oracle"]
    state = {s: (cfg.e_init_kwh / 2.0, cfg.e_init_kwh / 2.0) for s in strategies}
    daily_logs: Dict[str, List[Dict[str, object]]] = {s: [] for s in strategies}

    pv_15m_all = [downsample_1m_to_15m(pv_all[d]) for d in range(cfg.sim_days)]
    cs_15m_all = [clearsky_profile_15m(d + 1, cfg) for d in range(cfg.sim_days)]
    ev_15m_all = [downsample_1m_to_15m(ev_tot_all[d]) for d in range(cfg.sim_days)]

    ev_hist_concat = np.empty(0, dtype=float)
    for d in range(cfg.sim_days):
        day_num = d + 1
        prev_pv = pv_15m_all[d - 1] if d > 0 else None
        prev_cs = cs_15m_all[d - 1] if d > 0 else None
        pv_hat_15m, _ = forecast_pv_day_ahead(day_num, prev_pv, prev_cs, cfg)
        ev_hat_15m = forecast_ev_day_ahead(day_num, ev_hist_concat if d > 0 else None, cfg)
        ev_hist_concat = np.concatenate([ev_hist_concat, ev_15m_all[d]])

        for s in strategies:
            day_res = simulate_day_closed_loop(
                strategy=s,
                day_of_month=day_num,
                pv_1m=pv_all[d],
                ev_chargers_1m=ev_chg_all[d],
                cs_15m=cs_15m_all[d],
                price_1m=price_1m,
                init_block_energies_kwh=state[s],
                pv_hat_15m=pv_hat_15m,
                ev_hat_15m=ev_hat_15m,
                cfg=cfg,
            )
            state[s] = day_res["end_block_energies"]
            daily_logs[s].append(day_res)

    summary: Dict[str, Dict[str, object]] = {}
    base_margin_mvnd = None
    for s in strategies:
        days = daily_logs[s]
        ev_rev_m = sum(d["ev_revenue_vnd"] for d in days) / 1e6
        grid_cost_m = sum(d["grid_cost_vnd"] for d in days) / 1e6
        e_start_month = days[0]["e_start_kwh"]
        e_end_month = days[-1]["e_end_kwh"]
        adj_margin_m = (ev_rev_m - grid_cost_m) + ((e_end_month - e_start_month) * cfg.refill_price_vnd) / 1e6
        if s == "No opt.":
            base_margin_mvnd = adj_margin_m

        grid_off_kwh = sum(d["grid_offpeak_kwh"] for d in days)
        grid_norm_kwh = sum(d["grid_normal_kwh"] for d in days)
        grid_peak_kwh = sum(d["grid_peak_kwh"] for d in days)
        grid_mwh = (grid_off_kwh + grid_norm_kwh + grid_peak_kwh) / 1000.0
        mean_price = (grid_cost_m * 1e6) / max(1e-6, grid_mwh * 1000.0)

        max_1m = max(d["max_import_1m_kw"] for d in days)
        max_15m = max(d["max_import_15m_kw"] for d in days)
        mean_daily_max = float(np.mean([d["max_import_1m_kw"] for d in days]))
        pv_cur_kwh = sum(d["pv_curtail_kwh"] for d in days)
        throughput_mwh = sum(d["bess_throughput_kwh"] for d in days) / 1000.0
        mean_end_kwh = float(np.mean([d["e_end_kwh"] for d in days]))
        days_below_handover = sum(1 for d in days if d["e_end_kwh"] < cfg.e_target_kwh - 0.5)
        ev_delivered_kwh = sum(d["ev_delivered_kwh"] for d in days)

        da_ms_vals = [d["da_solve_ms"] for d in days if d["da_solve_ms"] > 0]
        mpc_p95_vals = [d["mpc_p95_ms"] for d in days if d["mpc_p95_ms"] > 0]

        summary[s] = {
            "adj_margin_mvnd": round(adj_margin_m, 3),
            "margin_change_pct": round(100.0 * (adj_margin_m - base_margin_mvnd) / base_margin_mvnd, 2) if base_margin_mvnd else 0.0,
            "grid_cost_mvnd": round(grid_cost_m, 3),
            "grid_energy_mwh": round(grid_mwh, 2),
            "grid_offpeak_kwh": round(grid_off_kwh, 1),
            "grid_normal_kwh": round(grid_norm_kwh, 1),
            "grid_peak_kwh": round(grid_peak_kwh, 1),
            "mean_price_vnd_kwh": round(mean_price, 0),
            "max_import_1m_kw": round(max_1m, 1),
            "max_import_15m_kw": round(max_15m, 1),
            "mean_daily_max_kw": round(mean_daily_max, 1),
            "pv_curtail_kwh": round(pv_cur_kwh, 1),
            "bess_throughput_mwh": round(throughput_mwh, 2),
            "mean_day_end_kwh": round(mean_end_kwh, 1),
            "month_end_kwh": round(e_end_month, 1),
            "days_below_handover": days_below_handover,
            "ev_delivered_kwh": round(ev_delivered_kwh, 1),
            "da_mean_ms": round(float(np.mean(da_ms_vals)) if da_ms_vals else 0.0, 1),
            "mpc_p95_ms": round(float(np.percentile(mpc_p95_vals, 95)) if mpc_p95_vals else 0.0, 1),
        }

    prop_wins = sum(
        1 for d in range(cfg.sim_days)
        if daily_logs["Proposed"][d]["adj_margin_vnd"] > daily_logs["No opt."][d]["adj_margin_vnd"]
    )
    stale_losses = sum(
        1 for d in range(cfg.sim_days)
        if daily_logs["Proposed_Stale"][d]["adj_margin_vnd"] < daily_logs["Proposed"][d]["adj_margin_vnd"]
    )

    return {
        "summary": summary,
        "highlights": {
            "proposed_win_days": prop_wins,
            "stale_loss_days": stale_losses,
            "peak_reduction_pct": round(
                100.0 * (summary["No opt."]["grid_peak_kwh"] - summary["Proposed"]["grid_peak_kwh"]) / summary["No opt."]["grid_peak_kwh"],
                1,
            ),
            "throughput_saved_pct": round(
                100.0 * (summary["Proposed_Stale"]["bess_throughput_mwh"] - summary["Proposed"]["bess_throughput_mwh"]) / summary["Proposed_Stale"]["bess_throughput_mwh"],
                1,
            ),
            "oracle_capture_pct": round(
                100.0 * (summary["Proposed"]["adj_margin_mvnd"] - summary["No opt."]["adj_margin_mvnd"])
                / max(1e-6, summary["Oracle"]["adj_margin_mvnd"] - summary["No opt."]["adj_margin_mvnd"]),
                1,
            ),
        },
        "daily_logs": daily_logs,
    }
