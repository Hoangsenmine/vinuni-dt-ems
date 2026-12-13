"""Configuration for the VinUni PV-BESS EV Charging Station Digital Twin.

All station capacities, tariffs, horizons, and penalty weights match Table I and
Section II-B of Digital_Twin_Framework.tex (Paper_CR.zip).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Dict, List, Tuple


@dataclass(frozen=True)
class ChargerSpec:
    """Physical rating of an EV charger unit."""

    charger_id: str
    kind: str  # "AC" or "DC"
    max_kw: float


@dataclass(frozen=True)
class VinUniStationConfig:
    """Immutable configuration matching the VinUni pilot case study."""

    station_name: str = "VinUni Pilot PV-BESS EVCS"
    latitude: float = 20.99
    longitude: float = 105.95
    tz_offset_hours: float = 7.0
    operation_mode: str = "OBSERVE_ONLY"

    # PV system
    pv_dc_kwp: float = 55.35
    pv_ac_limit_kw: float = 50.0
    pv_inv_eff: float = 0.97

    # BESS
    bess_capacity_kwh: float = 80.0
    bess_telemetry_nominal_kwh: float = 81.0
    bess_blocks: int = 2
    bess_block_cap_kwh: float = 40.0
    bess_block_pmax_da_kw: float = 20.0
    bess_block_pmax_rt_kw: float = 25.0
    bess_pack_nameplate_kw: float = 50.0
    bess_reserve_frac: float = 0.20
    bess_upper_frac: float = 1.00
    eta_ch: float = 0.95
    eta_dch: float = 0.95
    e_init_kwh: float = 40.0
    e_target_kwh: float = 40.0
    stale_telemetry_kwh: float = 12.0

    # Grid & chargers
    grid_limit_kw: float = 173.0
    export_allowed: bool = False
    chargers: Tuple[ChargerSpec, ...] = (
        ChargerSpec("AC-01", "AC", 11.0),
        ChargerSpec("AC-02", "AC", 11.0),
        ChargerSpec("AC-03", "AC", 11.0),
        ChargerSpec("DC-01", "DC", 30.0),
    )

    # Tariffs (VND/kWh)
    ev_service_tariff_vnd: float = 4000.0
    tou_offpeak_vnd: float = 1653.0   # 00:00-06:15
    tou_normal_vnd: float = 2755.0    # 06:15-17:45; 22:45-24:00
    tou_peak_vnd: float = 3835.0      # 17:45-22:45
    refill_price_vnd: float = 1653.0

    # Horizons & timings
    da_steps: int = 96
    da_dt_hours: float = 0.25         # 15 min
    mpc_horizon_steps: int = 10
    mpc_dt_hours: float = 1.0 / 60.0  # 1 min
    nominal_shift_min: int = 0
    mip_rel_gap: float = 0.01
    solve_limit_sec: float = 20.0

    # DA MILP penalty weights (VND/kWh)
    c_unmet_vnd: float = 1000.0
    c_reserve_vnd: float = 1_000_000.0

    # MPC penalty weights (VND/kWh)
    w_shortfall_vnd: float = 3835.0   # W_-
    w_excess_vnd: float = 1653.0      # W_+
    w_curtail_vnd: float = 2755.0     # W_cur
    w_backlog_vnd: float = 2000.0     # W_bl
    w_reserve_vnd: float = 1_000_000.0
    w_overflow_vnd: float = 1_000_000.0

    # Simulation calendar
    sim_year: int = 2026
    sim_month: int = 8
    sim_days: int = 31

    # Integration protocols (for UI & config API)
    protocols: Dict[str, str] = field(default_factory=lambda: {
        "ev_evse": "IEC 61851 / ISO 15118",
        "charger_mgmt": "OCPP 1.6J / 2.0.1",
        "fieldbus": "Modbus RTU/TCP, CAN, OPC UA (IEC 62541)",
        "backend": "MQTT / REST (TLS)",
        "ot_security": "IEC 62443 (local interlocks & watchdog)",
    })

    @property
    def block_reserve_kwh(self) -> float:
        return self.bess_block_cap_kwh * self.bess_reserve_frac

    @property
    def total_reserve_kwh(self) -> float:
        return self.bess_capacity_kwh * self.bess_reserve_frac

    @property
    def mean_buy_tariff_vnd(self) -> float:
        """Mean 15-min TOU price across 96 intervals (used as C_h)."""
        prices = [self.tou_price_at_minute(t * 15) for t in range(self.da_steps)]
        return sum(prices) / len(prices)

    def tou_period_at_minute(self, minute_of_day: int) -> str:
        """Return 'offpeak', 'normal', or 'peak' for minute in [0, 1439]."""
        m = minute_of_day % 1440
        if m < 375:  # 00:00 - 06:15
            return "offpeak"
        if 1065 <= m < 1365:  # 17:45 - 22:45
            return "peak"
        return "normal"

    def tou_price_at_minute(self, minute_of_day: int) -> float:
        """Return TOU purchase tariff (VND/kWh) at a given minute of day."""
        period = self.tou_period_at_minute(minute_of_day)
        if period == "offpeak":
            return self.tou_offpeak_vnd
        if period == "peak":
            return self.tou_peak_vnd
        return self.tou_normal_vnd


CFG = VinUniStationConfig()


def config_to_dict(cfg: VinUniStationConfig = CFG) -> Dict[str, object]:
    """Serialize station configuration for JSON API responses."""
    return {
        "station_name": cfg.station_name,
        "coordinates": {"lat": cfg.latitude, "lon": cfg.longitude, "tz": "UTC+7"},
        "operation_mode": cfg.operation_mode,
        "pv": {
            "dc_kwp": cfg.pv_dc_kwp,
            "ac_limit_kw": cfg.pv_ac_limit_kw,
            "inv_eff": cfg.pv_inv_eff,
        },
        "bess": {
            "capacity_kwh": cfg.bess_capacity_kwh,
            "telemetry_nominal_kwh": cfg.bess_telemetry_nominal_kwh,
            "blocks": cfg.bess_blocks,
            "block_cap_kwh": cfg.bess_block_cap_kwh,
            "pmax_da_kw": cfg.bess_block_pmax_da_kw,
            "pmax_rt_kw": cfg.bess_block_pmax_rt_kw,
            "reserve_pct": cfg.bess_reserve_frac * 100.0,
            "eta_ch": cfg.eta_ch,
            "eta_dch": cfg.eta_dch,
            "e_init_kwh": cfg.e_init_kwh,
            "e_target_kwh": cfg.e_target_kwh,
            "stale_telemetry_kwh": cfg.stale_telemetry_kwh,
        },
        "grid_limit_kw": cfg.grid_limit_kw,
        "export_allowed": cfg.export_allowed,
        "chargers": [
            {"id": c.charger_id, "kind": c.kind, "max_kw": c.max_kw}
            for c in cfg.chargers
        ],
        "tariffs_vnd_kwh": {
            "ev_service": cfg.ev_service_tariff_vnd,
            "offpeak": {"window": "00:00-06:15", "price": cfg.tou_offpeak_vnd},
            "normal": {"window": "06:15-17:45 & 22:45-24:00", "price": cfg.tou_normal_vnd},
            "peak": {"window": "17:45-22:45", "price": cfg.tou_peak_vnd},
        },
        "horizons": {
            "day_ahead": "24 h / 15 min (96 steps)",
            "mpc": "10 min / 1 min (10 steps)",
        },
        "protocols": cfg.protocols,
    }
