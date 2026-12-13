# VinUni DT-EMS — Digital Twin for PV–BESS EV Charging Station

Interactive web application implementing the supervisory Digital Twin architecture and two-timescale EMS (`Day-Ahead MILP + 1-min MPC`) from *A Digital Twin Framework for Energy Management of PV–BESS Integrated EV Charging Stations* (VinUni pilot station, `20.99° N, 105.95° E`), powered by the open-source **HiGHS** solver (`scipy.optimize.milp` + persistent `highspy.Highs`), **Flask**, and **Plotly.js**.

## Features
1. **Giám sát Trạm (Live Topology & Shadow Control):** SVG power-flow schematic (`55.35 kWp` PV, `80 kWh` / 2-block BESS, `3×11 kW AC + 1×30 kW DC`, `173 kW` zero-export grid PCC), 24h scrubber, and Shadow Mode setpoint approval with local OT interlock verification (`OBSERVE-ONLY`).
2. **Điều độ 2 Tầng (DA MILP + 1-min MPC):** 15-min power balance & BESS SoC tracking against soft Day-Ahead reference $E_{\mathrm{ref}}$ across 31 simulated days and 6 dispatch strategies.
3. **31 Ngày & Ablation:** Full benchmark table (`No opt.`, `DA-only`, `MPC-only`, `Proposed`, `Proposed_Stale 12 kWh`, `Oracle`), TOU tariff arbitrage chart, and 31-day margin strip.
4. **What-If (HiGHS Live):** On-demand HiGHS MILP + 1,440-step MPC solver testing demand charges, battery degradation costs, PV/EV scaling, initial SoC, and stale-state faults.
5. **Backend & Telemetry Health:** 500-request local RTT benchmark against `/api/analytics/anomaly`, live AoI / stale-SoC alert tester, and OT/IT protocol stack view.

## Local Quick Start
```bash
pip install -r requirements.txt
python app.py
# Open http://127.0.0.1:8060
```

Run tests:
```bash
python -m pytest tests/test_dt_engine.py -v
```

Recompute 31-day cache (optional; `cache/month_results.json` is included):
```bash
python precompute_cache.py
```

## Real-Time Edge Telemetry Ingestion
Push live measurements from the VinUni Edge Gateway (or any simulator) to the cloud backend:
```bash
python edge_simulator.py --url https://vinuni-dt-ems.onrender.com --interval 5
```
- `POST /api/telemetry/ingest` (optional `X-API-Key` header if `VINUNI_INGEST_KEY` env var is set)
- `GET /api/live/latest` & `GET /api/live/stream` (Server-Sent Events)

## Deploy Private/Public GitHub Repo to Render.com
1. Push this directory to a **Private** GitHub repository (`main` branch).
2. On [Render.com](https://render.com), click **New + -> Blueprint** (or **Web Service**), connect the private GitHub repo, and Render will automatically read `render.yaml` (`gunicorn app:app`).
3. Once deployed, share the generated `https://vinuni-dt-ems.onrender.com` URL (note: Free tier sleeps after 15 min of inactivity and takes ~30–50 s on cold start).
