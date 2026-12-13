/* VinUni PV-BESS EVCS Digital Twin Studio Frontend */

const STATE = {
  config: null,
  overview: null,
  dayCache: {},
  currentDay: 7,
  currentStep15: 72, // 18:00
  currentStrategy: "Proposed",
  playTimer: null,
  topoMode: "replay", // "replay" | "live"
  edgeSimTimer: null,
  edgeSimMinute: 540, // 09:00
  liveSource: null,
  lastLiveState: null,
};

const fmtNum = (val, dec = 1) =>
  Number(val).toLocaleString("vi-VN", {
    minimumFractionDigits: dec,
    maximumFractionDigits: dec,
  });

const stepToHHMM = (step) => {
  const m = step * 15;
  const hh = String(Math.floor(m / 60)).padStart(2, "0");
  const mm = String(m % 60).padStart(2, "0");
  return `${hh}:${mm}`;
};

const tariffInfoAtStep = (step) => {
  const m = step * 15;
  if (m < 375) return { label: "Thấp điểm (1.653 đ)", color: "#0D9488" };
  if (m >= 1065 && m < 1365) return { label: "Cao điểm (3.835 đ)", color: "#DC2626" };
  return { label: "Bình thường (2.755 đ)", color: "#2563EB" };
};

async function fetchJson(url, opts = {}) {
  const resp = await fetch(url, opts);
  if (!resp.ok) throw new Error(`HTTP ${resp.status}: ${await resp.text()}`);
  return resp.json();
}

async function getDayData(day) {
  if (!STATE.dayCache[day]) {
    STATE.dayCache[day] = await fetchJson(`/api/day/${day}`);
  }
  return STATE.dayCache[day];
}

function populateDaySelectors() {
  const ids = ["topo-day-select", "disp-day-select", "wi-day"];
  ids.forEach((id) => {
    const sel = document.getElementById(id);
    if (!sel) return;
    sel.innerHTML = "";
    for (let d = 1; d <= 31; d++) {
      const opt = document.createElement("option");
      opt.value = String(d);
      let tag = "";
      if (d === 2 || d === 23) tag = " (Ít nắng)";
      if (d === 7) tag = " (Nắng cao)";
      opt.textContent = `Ngày ${String(d).padStart(2, "0")}/08/2026${tag}`;
      if (d === STATE.currentDay) opt.selected = true;
      sel.appendChild(opt);
    }
  });
}

/* ==================== TAB 1: TOPOLOGY & SHADOW CONTROL ==================== */
async function updateTopologyView() {
  const dayData = await getDayData(STATE.currentDay);
  const s = dayData.strategies["Proposed"].series_15m;
  const idx = STATE.currentStep15;

  const pvKw = s.pv_used_kw[idx];
  const pvAvail = s.pv_avail_kw[idx];
  const pvCur = s.pv_curtail_kw[idx];
  const gridKw = s.grid_kw[idx];
  const bCh = s.bess_ch_kw[idx];
  const bDch = s.bess_dch_kw[idx];
  const bNet = bDch - bCh; // +discharge, -charge
  const socKwh = s.soc_kwh[idx];
  const socPct = s.soc_pct[idx];
  const eRef = s.e_ref_kwh[idx];
  const evKw = s.ev_kw[idx];
  const pvLim = s.pv_lim_kw[idx];

  const tInfo = tariffInfoAtStep(idx);
  document.getElementById("topo-time-label").textContent = `${stepToHHMM(idx)} · ${tInfo.label}`;

  document.getElementById("kpi-pv").textContent = `${fmtNum(pvAvail, 1)} kW`;
  document.getElementById("kpi-pv-sub").textContent = `Dùng: ${fmtNum(pvKw, 1)} kW · Cắt: ${fmtNum(pvCur, 1)} kW`;
  document.getElementById("kpi-ev").textContent = `${fmtNum(evKw, 1)} kW`;
  document.getElementById("kpi-bess").textContent = `${bNet >= 0 ? "+" : ""}${fmtNum(bNet, 1)} kW`;
  document.getElementById("kpi-bess-sub").textContent = `SoC: ${fmtNum(socKwh, 1)} kWh (${fmtNum(socPct, 0)}%)`;
  document.getElementById("kpi-grid").textContent = `${fmtNum(gridKw, 1)} kW`;
  document.getElementById("kpi-grid-sub").textContent = `Tải lưới: ${fmtNum((100 * gridKw) / 173, 1)}% / 173 kW`;
  document.getElementById("kpi-sync-sub").textContent = `E_ref: ${fmtNum(eRef, 1)} kWh`;

  // Update SVG live values
  document.getElementById("svg-grid-kw").textContent = `${fmtNum(gridKw, 1)} kW`;
  document.getElementById("svg-pv-kw").textContent = `${fmtNum(pvUsedOrAvail(pvKw, pvAvail), 1)} kW`;
  document.getElementById("svg-pv-cur").textContent = `Cắt giảm: ${fmtNum(pvCur, 1)} kW`;
  document.getElementById("svg-bess-kw").textContent =
    bNet > 0.1 ? `Xả +${fmtNum(bNet, 1)} kW` : bNet < -0.1 ? `Sạc ${fmtNum(-bNet, 1)} kW` : "Chờ (0.0 kW)";
  document.getElementById("svg-soc-bar").setAttribute("width", String(Math.max(4, Math.min(126, (socPct / 100) * 126))));
  document.getElementById("svg-soc-txt").textContent = `SoC: ${fmtNum(socKwh, 1)} kWh (${fmtNum(socPct, 0)}%)`;
  document.getElementById("svg-pv-lim").textContent = `P_lim PV: ${fmtNum(pvLim, 1)} kW`;

  document.getElementById("svg-ac1").textContent = `${fmtNum(dayData.chargers_15m["AC-01"][idx], 1)} kW`;
  document.getElementById("svg-ac2").textContent = `${fmtNum(dayData.chargers_15m["AC-02"][idx], 1)} kW`;
  document.getElementById("svg-ac3").textContent = `${fmtNum(dayData.chargers_15m["AC-03"][idx], 1)} kW`;
  document.getElementById("svg-dc1").textContent = `${fmtNum(dayData.chargers_15m["DC-01"][idx], 1)} kW`;
}

function renderLiveTopologyPacket(liveState) {
  STATE.lastLiveState = liveState;
  if (STATE.topoMode !== "live") return;

  const badge = document.getElementById("live-aoi-badge");
  const panel = document.getElementById("live-stream-panel");
  panel.classList.remove("hidden");

  if (!liveState || !liveState.latest) {
    badge.textContent = "Đang chờ gói Edge (POST /api/telemetry/ingest)...";
    document.getElementById("live-stream-count").textContent = "0 gói · Chưa có dữ liệu";
    return;
  }

  const p = liveState.latest;
  const aoi = liveState.aoi_live_sec ?? 0;
  const isStale = p.anomaly && p.anomaly.status !== "healthy";
  badge.textContent = `${p.source_local || p.hhmmss} (UTC+7) · AoI ${fmtNum(aoi, 1)}s · ${liveState.packet_count} gói`;

  const touMap = { offpeak: "Thấp điểm", normal: "Bình thường", peak: "Cao điểm" };
  const clockEl = document.getElementById("live-sync-clock");
  if (clockEl) {
    clockEl.textContent =
      `Giờ dữ liệu (UTC+7): ${p.source_local || p.hhmmss} | Server: ${liveState.server_local || "--"} | TOU: ${touMap[p.tou_period] || "--"} (${fmtNum(p.tou_price_vnd || 2755, 0)} đ)`;
  }
  const econEl = document.getElementById("live-econ-summary");
  if (econEl && p.totals) {
    econEl.textContent =
      `Tích lũy phiên: EV ${fmtNum(p.totals.ev_kwh, 2)} kWh · Tiền điện ${fmtNum(p.totals.grid_cost_vnd, 0)} đ · Lợi nhuận ${fmtNum(p.totals.margin_vnd, 0)} đ · DA MILP: ${fmtNum(p.da_solve_ms || 0, 1)} ms`;
  }

  document.getElementById("kpi-pv").textContent = `${fmtNum(p.pv_kw, 1)} kW`;
  document.getElementById("kpi-pv-sub").textContent = `Live Edge · AC limit: 50 kW`;
  document.getElementById("kpi-ev").textContent = `${fmtNum(p.ev_kw, 1)} kW`;
  document.getElementById("kpi-bess").textContent = `${p.bess_kw >= 0 ? "+" : ""}${fmtNum(p.bess_kw, 1)} kW`;
  document.getElementById("kpi-bess-sub").textContent = `SoC: ${fmtNum(p.bess_soc_kwh, 1)} kWh (${fmtNum(p.bess_soc_pct, 0)}%)`;
  document.getElementById("kpi-grid").textContent = `${fmtNum(p.grid_kw, 1)} kW`;
  document.getElementById("kpi-grid-sub").textContent = `Tải lưới: ${fmtNum((100 * p.grid_kw) / 173, 1)}% / 173 kW`;

  const syncEl = document.getElementById("kpi-sync");
  syncEl.textContent = isStale ? "STALE WARN" : "LIVE SYNC";
  syncEl.className = `kpi-val ${isStale ? "" : "emerald"}`;
  document.getElementById("kpi-sync-sub").textContent =
    `Raw: ${fmtNum(p.soc_raw_kwh, 1)} kWh · E_ref: ${fmtNum(p.e_ref_kwh, 1)} kWh`;

  // Update SVG diagram
  document.getElementById("svg-grid-kw").textContent = `${fmtNum(p.grid_kw, 1)} kW`;
  document.getElementById("svg-pv-kw").textContent = `${fmtNum(p.pv_kw, 1)} kW`;
  document.getElementById("svg-pv-cur").textContent = `Live AoI: ${fmtNum(aoi, 1)} s`;
  document.getElementById("svg-bess-kw").textContent =
    p.bess_kw > 0.1 ? `Xả +${fmtNum(p.bess_kw, 1)} kW` : p.bess_kw < -0.1 ? `Sạc ${fmtNum(-p.bess_kw, 1)} kW` : "Chờ (0.0 kW)";
  document.getElementById("svg-soc-bar").setAttribute("width", String(Math.max(4, Math.min(126, (p.bess_soc_pct / 100) * 126))));
  document.getElementById("svg-soc-txt").textContent = `SoC: ${fmtNum(p.bess_soc_kwh, 1)} kWh (${fmtNum(p.bess_soc_pct, 0)}%)`;
  document.getElementById("svg-pv-lim").textContent = `P_lim PV: ${fmtNum(p.mpc.pv_inverter_limit_kw, 1)} kW`;

  document.getElementById("svg-ac1").textContent = `${fmtNum(p.ev_chargers_kw[0], 1)} kW`;
  document.getElementById("svg-ac2").textContent = `${fmtNum(p.ev_chargers_kw[1], 1)} kW`;
  document.getElementById("svg-ac3").textContent = `${fmtNum(p.ev_chargers_kw[2], 1)} kW`;
  document.getElementById("svg-dc1").textContent = `${fmtNum(p.ev_chargers_kw[3], 1)} kW`;

  // Update Shadow Setpoints card with live MPC result
  const b = p.mpc.recommended_bess_kw;
  document.getElementById("sp-bess").textContent = `${b >= 0 ? "+" : ""}${fmtNum(b, 2)} kW`;
  document.getElementById("sp-grid").textContent = `${fmtNum(p.mpc.recommended_grid_kw, 2)} kW`;
  document.getElementById("sp-pvlim").textContent = `${fmtNum(p.mpc.pv_inverter_limit_kw, 2)} kW`;
  document.getElementById("sp-ms").textContent = `${fmtNum(p.mpc.solve_ms, 2)} ms`;

  // Update interlock warning if stale SoC or AoI detected
  const ilBox = document.getElementById("interlock-box");
  if (p.anomaly && p.anomaly.alerts && p.anomaly.alerts.length > 0) {
    ilBox.innerHTML =
      p.anomaly.alerts.map((a) => `<div class="il-item warn">[${a.code}] ${a.message}</div>`).join("") +
      `<div class="il-item ok">OT Local Interlocks giữ quyền ưu tiên</div>`;
  } else {
    ilBox.innerHTML = `
      <div class="il-item ok">SoC trong dải an toàn (20%–100%)</div>
      <div class="il-item ok">Công suất lưới &le; 173 kW &amp; Zero Export</div>
      <div class="il-item ok">OT Local Interlocks giữ quyền ưu tiên</div>`;
  }

  // Rolling live Plotly chart
  const hist = liveState.history || [];
  document.getElementById("live-stream-count").textContent = `${hist.length} gói gần nhất · SQLite Ring Buffer`;
  const xs = hist.map((h) => h.hhmmss);
  Plotly.react(
    "chart-live-stream",
    [
      { x: xs, y: hist.map((h) => h.pv_kw), name: "PV (kW)", type: "scatter", mode: "lines+markers", line: { color: "#D97706", width: 2 } },
      { x: xs, y: hist.map((h) => h.ev_kw), name: "Tải EV (kW)", type: "scatter", mode: "lines+markers", line: { color: "#10B981", width: 2 } },
      { x: xs, y: hist.map((h) => h.grid_kw), name: "Mua lưới (kW)", type: "scatter", mode: "lines+markers", line: { color: "#2563EB", width: 2 } },
      { x: xs, y: hist.map((h) => h.bess_soc_kwh), name: "SoC DT (kWh)", type: "scatter", mode: "lines", yaxis: "y2", line: { color: "#0D9488", width: 2.2 } },
      { x: xs, y: hist.map((h) => h.e_ref_kwh), name: "DA E_ref (kWh)", type: "scatter", mode: "lines", yaxis: "y2", line: { color: "#1E3A8A", width: 1.8, dash: "dash" } },
    ],
    {
      margin: { t: 20, r: 52, b: 32, l: 48 },
      yaxis: { title: "Công suất (kW)", gridcolor: "#E2E8F0" },
      yaxis2: { title: "SoC (kWh)", overlaying: "y", side: "right", range: [0, 84] },
      legend: { orientation: "h", y: 1.15, x: 0 },
      paper_bgcolor: "#FFFFFF",
      plot_bgcolor: "#FFFFFF",
      font: { family: "Plus Jakarta Sans, sans-serif", size: 11.5 },
    },
    { responsive: true, displayModeBar: false }
  );
}

function connectLiveSSE() {
  if (STATE.liveSource) return;
  const src = new EventSource("/api/live/stream");
  src.onmessage = (ev) => {
    try {
      const data = JSON.parse(ev.data);
      renderLiveTopologyPacket(data);
    } catch (_) {}
  };
  STATE.liveSource = src;
}

async function sendSimulatedEdgePacket() {
  const injectStale = document.getElementById("chk-live-stale").checked;
  await fetchJson("/api/live/simulate-step", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({
      day: STATE.currentDay,
      minute: STATE.edgeSimMinute,
      inject_stale: injectStale,
    }),
  });
  STATE.edgeSimMinute = (STATE.edgeSimMinute + 15) % 1440;
}

function setTopoMode(mode) {
  STATE.topoMode = mode;
  document.getElementById("mode-replay-btn").classList.toggle("active", mode === "replay");
  document.getElementById("mode-live-btn").classList.toggle("active", mode === "live");
  document.getElementById("replay-controls").classList.toggle("hidden", mode !== "replay");
  document.getElementById("replay-scrubber").classList.toggle("hidden", mode !== "replay");
  document.getElementById("live-controls").classList.toggle("hidden", mode !== "live");
  document.getElementById("live-stream-panel").classList.toggle("hidden", mode !== "live");

  if (mode === "live") {
    if (STATE.playTimer) {
      clearInterval(STATE.playTimer);
      STATE.playTimer = null;
      document.getElementById("btn-play-topo").textContent = "Phát 24h";
    }
    connectLiveSSE();
    fetchJson("/api/live/latest").then(renderLiveTopologyPacket);
  } else {
    if (STATE.edgeSimTimer) {
      clearInterval(STATE.edgeSimTimer);
      STATE.edgeSimTimer = null;
      document.getElementById("btn-edge-stream").textContent = "Bật Edge giả lập (3s/gói)";
    }
    const syncEl = document.getElementById("kpi-sync");
    syncEl.textContent = "SYNCED";
    syncEl.className = "kpi-val emerald";
    updateTopologyView();
    runSupervise("preview");
  }
}

function pvUsedOrAvail(u, a) {
  return a;
}

async function runSupervise(action = "preview") {
  const res = await fetchJson("/api/control/supervise", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({
      day: STATE.currentDay,
      minute: STATE.currentStep15 * 15,
      action,
    }),
  });
  const b = res.recommended_bess_kw;
  document.getElementById("sp-bess").textContent = `${b >= 0 ? "+" : ""}${fmtNum(b, 2)} kW`;
  document.getElementById("sp-grid").textContent = `${fmtNum(res.recommended_grid_kw, 2)} kW`;
  document.getElementById("sp-pvlim").textContent = `${fmtNum(res.pv_inverter_limit_kw, 2)} kW`;
  document.getElementById("sp-ms").textContent = `${fmtNum(res.mpc_solve_ms, 2)} ms`;

  const logEl = document.getElementById("supervise-log");
  if (res.history && res.history.length > 0) {
    logEl.innerHTML = res.history
      .map(
        (item) => `
      <div class="log-item">
        <span><strong>${item.action === "approve" ? "ĐÃ DUYỆT" : "TỪ CHỐI"}</strong> · Ngày ${item.day} ${item.hhmm}</span>
        <span class="mono">BESS ${item.recommended_bess_kw >= 0 ? "+" : ""}${fmtNum(item.recommended_bess_kw, 1)} kW · P_lim ${fmtNum(item.pv_inverter_limit_kw, 1)} kW</span>
      </div>`
      )
      .join("");
  }
}

/* ==================== TAB 2: TWO-TIMESCALE DISPATCH ==================== */
async function updateDispatchView() {
  const dayData = await getDayData(STATE.currentDay);
  const strat = dayData.strategies[STATE.currentStrategy];
  const s = strat.series_15m;
  const times = Array.from({ length: 96 }, (_, i) => stepToHHMM(i));

  document.getElementById("disp-day-kpis").textContent =
    `Lợi nhuận: ${fmtNum(strat.adj_margin_vnd / 1000, 1)} nghìn đ | Tiền điện: ${fmtNum(strat.grid_cost_vnd / 1000, 1)} nghìn đ | Đỉnh 1p: ${fmtNum(strat.max_import_1m_kw, 1)} kW | Qua pin: ${fmtNum(strat.bess_throughput_kwh, 1)} kWh`;

  const tariffShapes = [
    { type: "rect", xref: "x", yref: "paper", x0: "00:00", x1: "06:15", y0: 0, y1: 1, fillcolor: "rgba(13,148,136,0.06)", line: { width: 0 } },
    { type: "rect", xref: "x", yref: "paper", x0: "17:45", x1: "22:45", y0: 0, y1: 1, fillcolor: "rgba(220,38,38,0.06)", line: { width: 0 } },
  ];

  const tracesPower = [
    { x: times, y: s.grid_kw, name: "Mua lưới (kW)", type: "bar", marker: { color: "#60A5FA" } },
    { x: times, y: s.pv_used_kw, name: "PV sử dụng (kW)", type: "bar", marker: { color: "#FBBF24" } },
    { x: times, y: s.bess_dch_kw, name: "BESS xả (kW)", type: "bar", marker: { color: "#F97316" } },
    { x: times, y: s.ev_kw.map((v) => -v), name: "Tải sạc EV (kW)", type: "bar", marker: { color: "#10B981" } },
    { x: times, y: s.bess_ch_kw.map((v) => -v), name: "BESS sạc (kW)", type: "bar", marker: { color: "#1E3A8A" } },
  ];

  Plotly.react(
    "chart-power-balance",
    tracesPower,
    {
      barmode: "relative",
      margin: { t: 22, r: 20, b: 38, l: 52 },
      yaxis: { title: "Công suất (kW)", zeroline: true, gridcolor: "#E2E8F0" },
      xaxis: { nticks: 13, gridcolor: "#F1F5F9" },
      legend: { orientation: "h", y: 1.12, x: 0 },
      shapes: tariffShapes,
      paper_bgcolor: "#FFFFFF",
      plot_bgcolor: "#FFFFFF",
      font: { family: "Plus Jakarta Sans, sans-serif", size: 11.5 },
    },
    { responsive: true, displayModeBar: false }
  );

  const tracesSoc = [
    { x: times, y: s.soc_kwh, name: "SoC thực tế (kWh)", type: "scatter", mode: "lines", line: { color: "#0D9488", width: 2.5 }, fill: "tozeroy", fillcolor: "rgba(13,148,136,0.10)" },
    { x: times, y: s.e_ref_kwh, name: "Tham chiếu mềm E_ref (kWh)", type: "scatter", mode: "lines", line: { color: "#2563EB", width: 2, dash: "dash" } },
    { x: times, y: Array(96).fill(16), name: "Dự phòng 20% (16 kWh)", type: "scatter", mode: "lines", line: { color: "#DC2626", width: 1.2, dash: "dot" } },
  ];

  Plotly.react(
    "chart-soc-track",
    tracesSoc,
    {
      margin: { t: 20, r: 20, b: 35, l: 52 },
      yaxis: { title: "Năng lượng (kWh)", range: [0, 84], gridcolor: "#E2E8F0" },
      xaxis: { nticks: 13, gridcolor: "#F1F5F9" },
      legend: { orientation: "h", y: 1.15, x: 0 },
      shapes: tariffShapes,
      paper_bgcolor: "#FFFFFF",
      plot_bgcolor: "#FFFFFF",
      font: { family: "Plus Jakarta Sans, sans-serif", size: 11.5 },
    },
    { responsive: true, displayModeBar: false }
  );
}

/* ==================== TAB 3: 31-DAY PERFORMANCE & ABLATION ==================== */
function renderMonthlyTab() {
  const ov = STATE.overview;
  if (!ov) return;
  const sum = ov.summary;
  const hi = ov.highlights;

  document.getElementById("m-margin-pct").textContent = `+${fmtNum(sum["Proposed"].margin_change_pct, 2)}%`;
  document.getElementById("m-margin-abs").textContent = `${fmtNum(sum["No opt."].adj_margin_mvnd, 3)} → ${fmtNum(sum["Proposed"].adj_margin_mvnd, 3)} triệu đ`;
  document.getElementById("m-peak-cut").textContent = `-${fmtNum(hi.peak_reduction_pct, 1)}%`;
  document.getElementById("m-peak-kwh").textContent = `${fmtNum(sum["No opt."].grid_peak_kwh, 0)} → ${fmtNum(sum["Proposed"].grid_peak_kwh, 0)} kWh`;
  document.getElementById("m-win-days").textContent = `${hi.proposed_win_days} / 31`;
  document.getElementById("m-oracle-cap").textContent = `Đạt ${fmtNum(hi.oracle_capture_pct, 1)}% mức Oracle`;
  document.getElementById("m-sync-save").textContent = `-${fmtNum(hi.throughput_saved_pct, 1)}%`;
  document.getElementById("m-sync-sub").textContent = `${fmtNum(sum["Proposed_Stale"].bess_throughput_mwh, 2)} → ${fmtNum(sum["Proposed"].bess_throughput_mwh, 2)} MWh qua pin`;

  const keys = ["No opt.", "DA-only", "MPC-only", "Proposed", "Proposed_Stale", "Oracle"];
  const metrics = [
    ["Lợi nhuận hiệu chỉnh (triệu VNĐ)", "adj_margin_mvnd", 3],
    ["Thay đổi lợi nhuận (%)", "margin_change_pct", 2],
    ["Chi phí điện lưới (triệu VNĐ)", "grid_cost_mvnd", 3],
    ["Tổng điện mua lưới (MWh)", "grid_energy_mwh", 2],
    ["Đơn giá mua TB (VNĐ/kWh)", "mean_price_vnd_kwh", 0],
    ["Đỉnh mua lưới 1 phút (kW)", "max_import_1m_kw", 1],
    ["Đỉnh mua lưới 15 phút (kW)", "max_import_15m_kw", 1],
    ["Cắt giảm PV (kWh)", "pv_curtail_kwh", 1],
    ["Điện năng qua pin (MWh)", "bess_throughput_mwh", 2],
    ["Năng lượng cuối ngày TB (kWh)", "mean_day_end_kwh", 1],
    ["Số ngày dưới ngưỡng bàn giao", "days_below_handover", 0],
  ];

  const tbody = document.querySelector("#monthly-table tbody");
  tbody.innerHTML = metrics
    .map(([label, field, dec]) => {
      const cells = keys
        .map((k) => {
          const val = sum[k][field];
          const cls = k === "Proposed" ? "num highlight" : "num";
          const prefix = field === "margin_change_pct" && val > 0 ? "+" : "";
          return `<td class="${cls}">${prefix}${fmtNum(val, dec)}</td>`;
        })
        .join("");
      return `<tr><td>${label}</td>${cells}</tr>`;
    })
    .join("");

  // Tariff grouped bar chart
  const periods = ["Thấp điểm (00:00–06:15)", "Bình thường", "Cao điểm (17:45–22:45)"];
  const getArr = (k) => [sum[k].grid_offpeak_kwh, sum[k].grid_normal_kwh, sum[k].grid_peak_kwh];

  Plotly.react(
    "chart-tariff-bar",
    [
      { x: periods, y: getArr("No opt."), name: "No opt. (Reactive)", type: "bar", marker: { color: "#2563EB" } },
      { x: periods, y: getArr("Proposed"), name: "Proposed DT-EMS", type: "bar", marker: { color: "#F97316" } },
      { x: periods, y: getArr("Oracle"), name: "Oracle", type: "bar", marker: { color: "#0D9488" } },
    ],
    {
      barmode: "group",
      margin: { t: 25, r: 16, b: 42, l: 55 },
      yaxis: { title: "Điện năng mua (kWh)", gridcolor: "#E2E8F0" },
      legend: { orientation: "h", y: 1.12, x: 0 },
      paper_bgcolor: "#FFFFFF",
      plot_bgcolor: "#FFFFFF",
      font: { family: "Plus Jakarta Sans, sans-serif", size: 11.5 },
    },
    { responsive: true, displayModeBar: false }
  );

  const strip = ov.daily_strip;
  const days = strip.map((d) => `N${d.day}`);
  const gainVnd = strip.map((d) => (d.proposed_margin_vnd - d.reactive_margin_vnd) / 1000.0);

  Plotly.react(
    "chart-month-strip",
    [
      {
        x: days,
        y: gainVnd,
        name: "Chênh lệch lợi nhuận/ngày (nghìn VNĐ)",
        type: "bar",
        marker: { color: gainVnd.map((v) => (v >= 0 ? "#0D9488" : "#DC2626")) },
      },
    ],
    {
      margin: { t: 18, r: 20, b: 35, l: 58 },
      yaxis: { title: "Proposed − Reactive (nghìn đ)", zeroline: true, gridcolor: "#E2E8F0" },
      paper_bgcolor: "#FFFFFF",
      plot_bgcolor: "#FFFFFF",
      font: { family: "Plus Jakarta Sans, sans-serif", size: 11.5 },
    },
    { responsive: true, displayModeBar: false }
  );
}

/* ==================== TAB 4: LIVE WHAT-IF (HiGHS) ==================== */
async function runWhatIf() {
  const btn = document.getElementById("btn-run-whatif");
  const status = document.getElementById("wi-status");
  btn.disabled = true;
  btn.textContent = "Đang giải MILP + 1.440 bước MPC...";
  status.textContent = "Đang chạy bộ giải HiGHS trên backend...";

  try {
    const payload = {
      day: Number(document.getElementById("wi-day").value),
      demand_charge_vnd: Number(document.getElementById("wi-demand").value),
      degradation_vnd: Number(document.getElementById("wi-deg").value),
      cloud_scale: Number(document.getElementById("wi-cloud").value),
      ev_scale: Number(document.getElementById("wi-ev").value),
      initial_soc_kwh: Number(document.getElementById("wi-soc").value),
      use_stale_state: document.getElementById("wi-stale").checked,
      stale_state_kwh: 12.0,
    };

    const res = await fetchJson("/api/simulate/whatif", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
    });

    const dMargin = res.delta.net_margin_vnd;
    const dCost = res.delta.grid_cost_vnd;
    const dPeak = res.delta.peak_1m_kw;

    const dmEl = document.getElementById("wi-delta-margin");
    dmEl.textContent = `${dMargin >= 0 ? "+" : ""}${fmtNum(dMargin, 0)} đ`;
    dmEl.className = `kpi-val ${dMargin >= 0 ? "emerald" : ""}`;

    document.getElementById("wi-delta-cost").textContent = `${dCost >= 0 ? "+" : ""}${fmtNum(dCost, 0)} đ`;
    document.getElementById("wi-delta-peak").textContent = `${dPeak >= 0 ? "+" : ""}${fmtNum(dPeak, 1)} kW`;
    document.getElementById("wi-peak-sub").textContent =
      `${fmtNum(res.reactive.max_import_1m_kw, 1)} → ${fmtNum(res.proposed.max_import_1m_kw, 1)} kW`;
    document.getElementById("wi-solve-ms").textContent = `${fmtNum(res.total_wall_ms, 0)} ms`;
    document.getElementById("wi-mpc-sub").textContent =
      `DA ${fmtNum(res.proposed.da_solve_ms, 1)} ms · MPC p95 ${fmtNum(res.proposed.mpc_p95_ms, 2)} ms`;
    document.getElementById("wi-chart-badge").textContent = `Đã giải xong · Ngày ${res.day}`;
    status.textContent = `Hoàn tất (k_prev PV = ${res.params.pv_k_prev}, BESS qua pin: ${fmtNum(res.proposed.bess_throughput_kwh, 1)} kWh).`;

    const s = res.proposed.series_15m;
    const times = Array.from({ length: 96 }, (_, i) => stepToHHMM(i));
    Plotly.react(
      "chart-whatif",
      [
        { x: times, y: s.grid_kw, name: "Mua lưới (kW)", type: "bar", marker: { color: "#60A5FA" } },
        { x: times, y: s.pv_used_kw, name: "PV dùng (kW)", type: "bar", marker: { color: "#FBBF24" } },
        { x: times, y: s.bess_dch_kw, name: "BESS xả (kW)", type: "bar", marker: { color: "#F97316" } },
        { x: times, y: s.ev_kw.map((v) => -v), name: "Sạc EV (kW)", type: "bar", marker: { color: "#10B981" } },
        { x: times, y: s.soc_kwh, name: "SoC BESS (kWh)", type: "scatter", mode: "lines", yaxis: "y2", line: { color: "#0D9488", width: 2.5 } },
      ],
      {
        barmode: "relative",
        margin: { t: 24, r: 52, b: 38, l: 52 },
        yaxis: { title: "Công suất (kW)", gridcolor: "#E2E8F0" },
        yaxis2: { title: "SoC (kWh)", overlaying: "y", side: "right", range: [0, 84] },
        xaxis: { nticks: 13 },
        legend: { orientation: "h", y: 1.12, x: 0 },
        paper_bgcolor: "#FFFFFF",
        plot_bgcolor: "#FFFFFF",
        font: { family: "Plus Jakarta Sans, sans-serif", size: 11.5 },
      },
      { responsive: true, displayModeBar: false }
    );
  } catch (err) {
    status.textContent = `Lỗi: ${err.message}`;
  } finally {
    btn.disabled = false;
    btn.textContent = "Chạy tối ưu trực tiếp (HiGHS)";
  }
}

/* ==================== TAB 5: BACKEND & TELEMETRY HEALTH ==================== */
async function runRttBenchmark() {
  const btn = document.getElementById("btn-run-rtt");
  btn.disabled = true;
  btn.textContent = "Đang gửi 500 requests...";
  try {
    const res = await fetchJson("/api/benchmark/rtt", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ n_requests: 500 }),
    });
    document.getElementById("rtt-ok").textContent = `${res.requests_succeeded} / ${res.requests_total}`;
    document.getElementById("rtt-mean").textContent = `${fmtNum(res.mean_rtt_ms, 2)} ms`;
    document.getElementById("rtt-med").textContent = `${fmtNum(res.median_rtt_ms, 2)} ms`;
    document.getElementById("rtt-p95").textContent = `${fmtNum(res.p95_rtt_ms, 2)} ms`;
    document.getElementById("rtt-max").textContent = `${fmtNum(res.max_rtt_ms, 2)} ms`;
  } finally {
    btn.disabled = false;
    btn.textContent = "Chạy Benchmark 500 Requests";
  }
}

async function runAnomalyCheck() {
  const aoi = Number(document.getElementById("an-aoi").value);
  const rawSoc = Number(document.getElementById("an-raw-soc").value);
  const res = await fetchJson("/api/analytics/anomaly", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({
      pv_kw: 34.2,
      ev_kw: 38.5,
      grid_kw: 26.4,
      soc_dt_kwh: 40.0,
      soc_raw_kwh: rawSoc,
      aoi_sec: aoi,
    }),
  });
  const el = document.getElementById("anomaly-result");
  if (res.alerts.length === 0) {
    el.innerHTML = `<div class="alert-card healthy"><strong>Hệ thống bình thường</strong> · Độ lệch SoC: ${fmtNum(res.soc_drift_kwh, 1)} kWh · AoI: ${res.aoi_sec} s · Xử lý: ${res.processing_ms} ms</div>`;
  } else {
    el.innerHTML = res.alerts
      .map((a) => `<div class="alert-card ${a.severity}"><strong>[${a.code}]</strong> ${a.message}</div>`)
      .join("");
  }
}

function renderProtocols() {
  const p = STATE.config?.protocols;
  if (!p) return;
  const labels = [
    ["EV – EVSE", p.ev_evse],
    ["Quản lý trụ sạc", p.charger_mgmt],
    ["Fieldbus công nghiệp", p.fieldbus],
    ["Backend DT", p.backend],
    ["An ninh OT", p.ot_security],
  ];
  document.getElementById("protocol-grid").innerHTML = labels
    .map(([k, v]) => `<div class="proto-card"><div class="proto-k">${k}</div><div class="proto-v">${v}</div></div>`)
    .join("");
}

/* ==================== BOOTSTRAP & EVENTS ==================== */
function bindEvents() {
  // Tab switching
  document.querySelectorAll(".tab-btn").forEach((btn) => {
    btn.addEventListener("click", () => {
      document.querySelectorAll(".tab-btn").forEach((b) => {
        b.classList.remove("active");
        b.setAttribute("aria-selected", "false");
      });
      document.querySelectorAll(".tab-pane").forEach((p) => p.classList.remove("active"));
      btn.classList.add("active");
      btn.setAttribute("aria-selected", "true");
      const target = btn.dataset.tab;
      document.getElementById(`tab-${target}`).classList.add("active");

      if (target === "dispatch") updateDispatchView();
      if (target === "monthly") renderMonthlyTab();
      if (target === "whatif" && !document.getElementById("chart-whatif").data) runWhatIf();
      setTimeout(() => window.dispatchEvent(new Event("resize")), 40);
    });
  });

  // Day & time controls
  document.getElementById("topo-day-select").addEventListener("change", (e) => {
    STATE.currentDay = Number(e.target.value);
    document.getElementById("disp-day-select").value = String(STATE.currentDay);
    updateTopologyView();
    runSupervise("preview");
  });

  document.querySelectorAll("[data-jump-day]").forEach((btn) => {
    btn.addEventListener("click", () => {
      STATE.currentDay = Number(btn.dataset.jumpDay);
      document.getElementById("topo-day-select").value = String(STATE.currentDay);
      document.getElementById("disp-day-select").value = String(STATE.currentDay);
      updateTopologyView();
      runSupervise("preview");
    });
  });

  document.getElementById("topo-time-slider").addEventListener("input", (e) => {
    STATE.currentStep15 = Number(e.target.value);
    updateTopologyView();
  });

  document.getElementById("btn-play-topo").addEventListener("click", () => {
    const btn = document.getElementById("btn-play-topo");
    if (STATE.playTimer) {
      clearInterval(STATE.playTimer);
      STATE.playTimer = null;
      btn.textContent = "Phát 24h";
      return;
    }
    btn.textContent = "Tạm dừng";
    STATE.playTimer = setInterval(() => {
      STATE.currentStep15 = (STATE.currentStep15 + 1) % 96;
      document.getElementById("topo-time-slider").value = String(STATE.currentStep15);
      updateTopologyView();
    }, 280);
  });

  document.getElementById("btn-sp-refresh").addEventListener("click", () => runSupervise("preview"));
  document.getElementById("btn-sp-approve").addEventListener("click", () => runSupervise("approve"));
  document.getElementById("btn-sp-reject").addEventListener("click", () => runSupervise("reject"));

  document.getElementById("disp-day-select").addEventListener("change", (e) => {
    STATE.currentDay = Number(e.target.value);
    document.getElementById("topo-day-select").value = String(STATE.currentDay);
    updateDispatchView();
  });

  document.getElementById("disp-strat-select").addEventListener("change", (e) => {
    STATE.currentStrategy = e.target.value;
    updateDispatchView();
  });

  // What-If sliders
  const wiBindings = [
    ["wi-demand", "wi-demand-val", (v) => `${Number(v).toLocaleString("vi-VN")} VNĐ/kW/tháng`],
    ["wi-deg", "wi-deg-val", (v) => `${Number(v).toLocaleString("vi-VN")} VNĐ/kWh`],
    ["wi-cloud", "wi-cloud-val", (v) => `${Number(v).toFixed(2)}×`],
    ["wi-ev", "wi-ev-val", (v) => `${Number(v).toFixed(2)}×`],
    ["wi-soc", "wi-soc-val", (v) => `${v} kWh`],
  ];
  wiBindings.forEach(([inId, outId, fn]) => {
    document.getElementById(inId).addEventListener("input", (e) => {
      document.getElementById(outId).textContent = fn(e.target.value);
    });
  });
  document.getElementById("btn-run-whatif").addEventListener("click", runWhatIf);

  // Health tab
  document.getElementById("btn-run-rtt").addEventListener("click", runRttBenchmark);

  // Live Stream mode controls
  document.getElementById("mode-replay-btn").addEventListener("click", () => setTopoMode("replay"));
  document.getElementById("mode-live-btn").addEventListener("click", () => setTopoMode("live"));
  document.getElementById("btn-edge-step").addEventListener("click", sendSimulatedEdgePacket);
  document.getElementById("btn-replan-da").addEventListener("click", async () => {
    await fetchJson("/api/live/replan-da", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ k_prev: 0.75 }),
    });
    fetchJson("/api/live/latest").then(renderLiveTopologyPacket);
  });
  document.getElementById("btn-edge-stream").addEventListener("click", () => {
    const btn = document.getElementById("btn-edge-stream");
    if (STATE.edgeSimTimer) {
      clearInterval(STATE.edgeSimTimer);
      STATE.edgeSimTimer = null;
      btn.textContent = "Bật Edge giả lập (3s/gói)";
      return;
    }
    btn.textContent = "Tạm dừng Edge";
    sendSimulatedEdgePacket();
    STATE.edgeSimTimer = setInterval(sendSimulatedEdgePacket, 3000);
  });
  document.getElementById("btn-edge-clear").addEventListener("click", async () => {
    await fetchJson("/api/live/clear", { method: "POST" });
    fetchJson("/api/live/latest").then(renderLiveTopologyPacket);
  });
  document.getElementById("an-aoi").addEventListener("input", (e) => {
    document.getElementById("an-aoi-val").textContent = `${e.target.value} s`;
    runAnomalyCheck();
  });
  document.getElementById("an-raw-soc").addEventListener("input", (e) => {
    document.getElementById("an-raw-soc-val").textContent = `${e.target.value} kWh`;
    runAnomalyCheck();
  });
  document.getElementById("btn-test-anomaly").addEventListener("click", runAnomalyCheck);
}

async function init() {
  populateDaySelectors();
  bindEvents();
  const origin = window.location.origin;
  const cliEl = document.getElementById("edge-cli-example");
  if (cliEl) cliEl.textContent = `python edge_simulator.py --url ${origin} --interval 5`;
  const [cfg, ov] = await Promise.all([fetchJson("/api/config"), fetchJson("/api/overview")]);
  STATE.config = cfg;
  STATE.overview = ov;
  renderProtocols();
  await updateTopologyView();
  await runSupervise("preview");
  await runAnomalyCheck();
}

document.addEventListener("DOMContentLoaded", init);
