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
    `Errore modello: ${d.interventions_by_model_error} | Comportamento: ${d.interventions_by_patient_behavior}`;
  document.getElementById("kpiMae").textContent =
    d.avg_prediction_mae_mmol !== null && d.avg_prediction_mae_mmol !== undefined
      ? `${d.avg_prediction_mae_mmol.toFixed(2)} mmol/L`
      : "n/d (dati insufficienti)";
  document.getElementById("kpiCohort").textContent =
    `Pazienti: ${d.total_patients} | Medici: ${d.total_doctors} | Regolarità: ${d.avg_meals_per_patient_per_day}/gg`;
  document.getElementById("kpiLatency").textContent = d.service_available ? `${d.avg_ml_latency_ms.toFixed(2)} ms` : "N/D";
  document.getElementById("kpiSla").textContent = d.service_available ? `${d.overall_sla_compliance_rate.toFixed(1)}%` : "0.0% (Offline)";
  // Le statistiche vengono da una vista aggregata rigenerata periodicamente (punto 12).
  const generated = d.aggregates_generated_at
    ? `Statistiche aggregate generate il ${formatDateTime(d.aggregates_generated_at)} (aggiornate ogni 15 minuti).`
    : "Statistiche aggregate: data di generazione non disponibile.";
  // Gruppi con meno di 5 pazienti non compaiono: non si risale al singolo paziente.
  document.getElementById("aggregatesGeneratedAt").textContent = d.small_group_suppressed
    ? `${generated} Il centro ha meno di 5 pazienti: le statistiche non vengono mostrate.`
    : `${generated} Le classi e le settimane con meno di 5 pazienti non compaiono.`;
  document.getElementById("kpiPods").textContent =
    `Pod ML online: ${d.ml_pods_online} | Error rate: ${d.overall_error_rate.toFixed(2)}%`;

  const wCtx = document.getElementById("weeklyChart").getContext("2d");
  if (weeklyChart) weeklyChart.destroy();
  weeklyChart = new Chart(wCtx, {
    type: "bar",
    data: {
      labels: d.weekly_interventions.map((w) => w.week_label),
      datasets: [
        {
          label: "Comportamento Paziente",
          data: d.weekly_interventions.map((w) => w.patient_behavior_count),
          backgroundColor: "#ef8a17",
        },
        {
          label: "Errore Modello",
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
    "1: Ipo Severa",
    "2: Ipo Lieve",
    "3: Pre-target",
    "4: Ottimale",
    "5: Sopra Target",
    "6: Iper Elevata",
    "7: Iper Grave",
  ];
  riskChart = new Chart(rCtx, {
    type: "bar",
    data: {
      labels: riskLabels,
      datasets: [
        {
          label: "Occorrenze Aggregate",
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
    tbody.innerHTML = '<tr><td colspan="8" class="muted">Nessun pod ML raggiungibile al momento.</td></tr>';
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

// Misure dell'SLA monitor: percorso completo visto da un paziente, dal gateway in poi.
function renderSlaMonitor(m) {
  const body = document.getElementById("slaMonitorBody");
  if (!m || m.forecast_checks === 0) {
    body.innerHTML = '<tr><td colspan="7" class="muted">Nessuna misura dell\'SLA monitor nelle ultime 24 ore.</td></tr>';
    return;
  }
  const pct = (v) => (v === null || v === undefined ? "n/d" : `${v.toFixed(2)}%`);
  const ms = (v) => (v === null || v === undefined ? "n/d" : `${v.toFixed(0)} ms`);
  const availOk = m.forecast_availability_pct !== null && m.forecast_availability_pct >= 99.5;
  const p99Ok = m.forecast_p99_ms !== null && m.forecast_p99_ms <= 1000;
  const quality = { ok: ["badge-green", "nei limiti"], alert: ["badge-red", "in allarme"],
    insufficient_data: ["badge-orange", "dati insufficienti"] }[m.model_quality_status] || ["badge-orange", "non disponibile"];
  body.innerHTML = `
    <tr>
      <td>${m.forecast_checks}</td>
      <td><span class="badge ${availOk ? "badge-green" : "badge-red"}">${pct(m.forecast_availability_pct)}</span></td>
      <td>${ms(m.forecast_p95_ms)}</td>
      <td><span class="badge ${p99Ok ? "badge-green" : "badge-red"}">${ms(m.forecast_p99_ms)}</span></td>
      <td>${pct(m.ingest_ok_pct)} (${m.ingest_checks})</td>
      <td><span class="badge ${quality[0]}">${quality[1]}</span></td>
      <td>${m.last_check_at ? formatDateTime(m.last_check_at) : "n/d"}</td>
    </tr>`;
}
