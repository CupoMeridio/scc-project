let weeklyChart = null;
let riskChart = null;

document.addEventListener("DOMContentLoaded", async () => {
  if (!(await requireAuth("manager"))) return;
  document.getElementById("refreshManagerBtn").addEventListener("click", loadManagerDashboard);
  await loadManagerDashboard();
});

async function loadManagerDashboard() {
  const d = await apiFetch("/api/manager/dashboard");

  document.getElementById("kpiTotalIv").textContent = d.total_interventions;
  document.getElementById("kpiIvSplit").textContent =
    `Model error: ${d.interventions_by_model_error} | Behaviour: ${d.interventions_by_patient_behavior}`;
  document.getElementById("kpiMae").textContent =
    d.avg_prediction_mae_mmol !== null && d.avg_prediction_mae_mmol !== undefined
      ? `${d.avg_prediction_mae_mmol.toFixed(2)} mmol/L`
      : "n/a (insufficient data)";
  document.getElementById("kpiCohort").textContent =
    `Patients: ${d.total_patients} | Doctors: ${d.total_doctors} | Regularity: ${d.avg_meals_per_patient_per_day}/day`;
  document.getElementById("kpiLatency").textContent = d.service_available ? `${d.avg_ml_latency_ms.toFixed(2)} ms` : "N/A";
  document.getElementById("kpiSla").textContent = d.service_available ? `${d.overall_sla_compliance_rate.toFixed(1)}%` : "0.0% (Offline)";
  // The statistics come from an aggregate view refreshed periodically (point 12).
  const generated = d.aggregates_generated_at
    ? `Aggregate statistics generated on ${formatDateTime(d.aggregates_generated_at)} (refreshed every 15 minutes).`
    : "Aggregate statistics: generation date not available.";
  // Groups with fewer than 5 patients are not shown: no single patient can be singled out.
  document.getElementById("aggregatesGeneratedAt").textContent = d.small_group_suppressed
    ? `${generated} The center has fewer than 5 patients: the statistics are not shown.`
    : `${generated} Classes and weeks with fewer than 5 patients are not shown.`;
  document.getElementById("kpiPods").textContent =
    `ML pods online: ${d.ml_pods_online} | Error rate: ${d.overall_error_rate.toFixed(2)}%`;

  const wCtx = document.getElementById("weeklyChart").getContext("2d");
  if (weeklyChart) weeklyChart.destroy();
  weeklyChart = new Chart(wCtx, {
    type: "bar",
    data: {
      labels: d.weekly_interventions.map((w) => w.week_label),
      datasets: [
        {
          label: "Patient Behaviour",
          data: d.weekly_interventions.map((w) => w.patient_behavior_count),
          backgroundColor: "#ef8a17",
        },
        {
          label: "Model Error",
          data: d.weekly_interventions.map((w) => w.model_error_count),
          backgroundColor: "#145da0",
        },
      ],
    },
    options: {
      responsive: true,
      maintainAspectRatio: false,
      scales: { x: { stacked: true }, y: { stacked: true, beginAtZero: true } },
    },
  });

  const rCtx = document.getElementById("riskChart").getContext("2d");
  if (riskChart) riskChart.destroy();
  const riskLabels = [
    "1: Severe Hypo",
    "2: Mild Hypo",
    "3: Pre-target",
    "4: Optimal",
    "5: Above Target",
    "6: High Hyper",
    "7: Severe Hyper",
  ];
  riskChart = new Chart(rCtx, {
    type: "bar",
    data: {
      labels: riskLabels,
      datasets: [
        {
          label: "Aggregate Occurrences",
          data: [1, 2, 3, 4, 5, 6, 7].map((k) => d.aggregated_risk_distribution[String(k)] || 0),
          backgroundColor: ["#b91c1c", "#ef4444", "#f59e0b", "#16a34a", "#f59e0b", "#ea580c", "#991b1b"],
        },
      ],
    },
    options: {
      responsive: true,
      maintainAspectRatio: false,
      plugins: { legend: { display: false } },
      scales: { y: { beginAtZero: true } },
    },
  });

  renderSlaMonitor(d.sla_monitor);

  const tbody = document.getElementById("podsTableBody");
  if (d.ml_pods.length === 0) {
    tbody.innerHTML = '<tr><td colspan="8" class="muted">No ML pod reachable at the moment.</td></tr>';
    return;
  }
  tbody.innerHTML = d.ml_pods
    .map(
      (p) => `
      <tr>
        <td><code>${escapeHtml(p.instance_id)}</code></td>
        <td><span class="badge ${p.service_status === "healthy" ? "badge-green" : "badge-red"}">${escapeHtml(p.service_status)}</span></td>
        <td>${p.uptime_seconds.toFixed(0)}</td>
        <td>${p.total_predictions}</td>
        <td>${p.avg_process_latency_ms.toFixed(2)} ms</td>
        <td>${p.max_process_latency_ms.toFixed(2)} ms</td>
        <td>${p.sla_compliance_rate.toFixed(1)}%</td>
        <td>${p.error_rate.toFixed(2)}%</td>
      </tr>`
    )
    .join("");
}

// SLA monitor measures: full path as seen by a patient, from the gateway onwards.
function renderSlaMonitor(m) {
  const body = document.getElementById("slaMonitorBody");
  if (!m || m.forecast_checks === 0) {
    body.innerHTML = '<tr><td colspan="7" class="muted">No SLA monitor measure in the last 24 hours.</td></tr>';
    return;
  }
  const pct = (v) => (v === null || v === undefined ? "n/a" : `${v.toFixed(2)}%`);
  const ms = (v) => (v === null || v === undefined ? "n/a" : `${v.toFixed(0)} ms`);
  const availOk = m.forecast_availability_pct !== null && m.forecast_availability_pct >= 99.5;
  const p99Ok = m.forecast_p99_ms !== null && m.forecast_p99_ms <= 1000;
  const quality = { ok: ["badge-green", "within limits"], alert: ["badge-red", "alerting"],
    insufficient_data: ["badge-orange", "insufficient data"] }[m.model_quality_status] || ["badge-orange", "not available"];
  body.innerHTML = `
    <tr>
      <td>${m.forecast_checks}</td>
      <td><span class="badge ${availOk ? "badge-green" : "badge-red"}">${pct(m.forecast_availability_pct)}</span></td>
      <td>${ms(m.forecast_p95_ms)}</td>
      <td><span class="badge ${p99Ok ? "badge-green" : "badge-red"}">${ms(m.forecast_p99_ms)}</span></td>
      <td>${pct(m.ingest_ok_pct)} (${m.ingest_checks})</td>
      <td><span class="badge ${quality[0]}">${quality[1]}</span></td>
      <td>${m.last_check_at ? formatDateTime(m.last_check_at) : "n/a"}</td>
    </tr>`;
}
