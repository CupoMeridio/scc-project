let doctorChart = null;
let selectedPatientId = null;
// Pazienti che hanno revocato il consenso (dalla lista): il pulsante di revoca non serve più.
let withdrawnPatientIds = new Set();
let activeDocRange = "week";

document.addEventListener("DOMContentLoaded", async () => {
  if (!(await requireAuth("doctor"))) return;

  document.getElementById("toggleRegisterBtn").addEventListener("click", () => {
    document.getElementById("registerCard").classList.toggle("hidden");
  });

  document.getElementById("ivType").addEventListener("change", (e) => {
    const wrap = document.getElementById("ivNewDietWrap");
    wrap.classList.toggle("hidden", e.target.value !== "diet_change");
  });

  document.querySelectorAll("#docRangeButtons button").forEach((btn) => {
    btn.addEventListener("click", async () => {
      document.querySelectorAll("#docRangeButtons button").forEach((b) => b.classList.remove("active"));
      btn.classList.add("active");
      activeDocRange = btn.dataset.range;
      if (selectedPatientId) await loadPatientDetail(selectedPatientId, activeDocRange);
    });
  });

  document.getElementById("registerPatientForm").addEventListener("submit", onRegisterPatient);
  document.getElementById("dietForm").addEventListener("submit", onUpdateDiet);
  document.getElementById("interventionForm").addEventListener("submit", onCreateIntervention);
  document.getElementById("reviewAllFlagsBtn").addEventListener("click", () => reviewFlags(null));
  document.getElementById("withdrawConsentBtn").addEventListener("click", onWithdrawConsent);

  await loadPatientsList(true);
});

async function loadPatientsList(selectFirst = false) {
  const patients = await apiFetch("/api/doctor/patients");
  withdrawnPatientIds = new Set(patients.filter((p) => p.consent_withdrawn).map((p) => p.patient_id));
  const listEl = document.getElementById("patientsList");

  if (patients.length === 0) {
    listEl.innerHTML = '<p class="muted">Nessun paziente assegnato.</p>';
    return;
  }

  if (selectFirst && !selectedPatientId) {
    selectedPatientId = patients[0].patient_id;
  }

  listEl.innerHTML = patients
    .map(
      (p) => `
      <div class="patient-item ${p.patient_id === selectedPatientId ? "selected" : ""}" data-id="${p.patient_id}">
        <div>
          <strong>${escapeHtml(p.full_name)}</strong> <span class="muted">(#${escapeHtml(p.patient_code)})</span><br>
          <span class="muted">${p.consent_withdrawn ? "Consenso revocato: dati in cancellazione" : escapeHtml(p.status_summary)}</span>
        </div>
        <span class="dot dot-${escapeHtml(p.status_color)}" title="${escapeHtml(p.status_summary)}"></span>
      </div>`
    )
    .join("");

  listEl.querySelectorAll(".patient-item").forEach((el) => {
    el.addEventListener("click", async () => {
      selectedPatientId = Number(el.dataset.id);
      listEl.querySelectorAll(".patient-item").forEach((item) => item.classList.remove("selected"));
      el.classList.add("selected");
      await loadPatientDetail(selectedPatientId, activeDocRange);
    });
  });

  if (selectedPatientId) {
    await loadPatientDetail(selectedPatientId, activeDocRange);
  }
}

async function loadPatientDetail(patientId, range) {
  const d = await apiFetch(`/api/doctor/patients/${patientId}?range=${encodeURIComponent(range)}`);

  document.getElementById("detailName").textContent = `${d.full_name} (Codice ${d.patient_code})`;
  document.getElementById("detailMeta").textContent =
    `Email: ${d.email} | Dieta attuale: ${d.diet_carb_limit_g} g | Target: ${d.target_min_mmol}–${d.target_max_mmol} mmol/L | ` +
    `Pasti sopra dieta: ${d.trends.above_diet_meals_pct}% | Regolarità: ${d.trends.meal_regularity_per_day} pasti/giorno`;

  document.getElementById("withdrawConsentBtn").classList.toggle("hidden", withdrawnPatientIds.has(patientId));

  document.getElementById("dietCarbLimit").value = d.diet_carb_limit_g;
  document.getElementById("dietMinMmol").value = d.target_min_mmol;
  document.getElementById("dietMaxMmol").value = d.target_max_mmol;

  const t = d.trends;
  const meanErr = t.mean_prediction_error_mmol;
  const hasMeanErr = meanErr !== null && meanErr !== undefined;
  const hasWarning = t.detected_trends.some((x) => x.severity === "warning");
  const trendBox = document.getElementById("trendAlert");
  trendBox.classList.remove("hidden");
  trendBox.className = `banner ${hasWarning || (hasMeanErr && Math.abs(meanErr) > 0.35) ? "banner-orange" : "banner-green"}`;
  trendBox.innerHTML =
    `<strong>Trend del periodo (RF12):</strong><ul class="trend-list">` +
    t.detected_trends.map((x) => `<li>${escapeHtml(x.label)}</li>`).join("") +
    `</ul>` +
    `<strong>Modello:</strong> ${escapeHtml(t.model_bias_label)} ` +
    `(errore medio ${hasMeanErr ? `${meanErr >= 0 ? "+" : ""}${meanErr.toFixed(2)}` : "n/d"} mmol/L, ` +
    `deviazioni significative ${t.significant_deviations_count} su ${t.evaluated_predictions} previsioni verificabili) — ` +
    `Segnalazioni ipo/iper nel periodo: <strong>${t.flagged_events_count}</strong>.`;

  const sampled = downsampleReadings(d.readings);
  // Le previsioni a +30 min sono i valori reali prodotti dal modello alla dichiarazione
  // del pasto (RF10), non un campo inventato per singola lettura.
  const predicted = alignMealForecasts(sampled, d.meals);
  const significant = alignSignificantDeviations(sampled, d.deviations);

  doctorChart = renderGlucoseChart("doctorChart", doctorChart, sampled, [
    {
      label: "Misurato CGM (mmol/L)",
      data: sampled.map((r) => r.glucose_mmol),
      borderColor: "#162231",
      tension: 0.25,
      pointRadius: 2,
    },
    {
      label: "Predetto +30m (mmol/L)",
      data: predicted,
      borderColor: "#145da0",
      tension: 0.25,
      pointRadius: 2,
    },
    {
      label: "Deviazione significativa (RF11)",
      data: significant,
      borderColor: "#dc2626",
      backgroundColor: "#dc2626",
      showLine: false,
      pointRadius: 6,
      pointStyle: "rectRot",
    },
    {
      label: "Soglia Target Max",
      data: sampled.map(() => d.target_max_mmol),
      borderColor: "#dc2626",
      borderDash: [6, 4],
      pointRadius: 0,
    },
  ]);

  renderPendingFlags(d.pending_flags);
  renderDeviations(d.deviations);

  const ivBody = document.getElementById("interventionsTable");
  if (d.interventions.length === 0) {
    ivBody.innerHTML = '<tr><td colspan="4" class="muted">Nessun intervento registrato per questo paziente.</td></tr>';
  } else {
    ivBody.innerHTML = d.interventions
      .map(
        (iv) => `
        <tr>
          <td>${escapeHtml(formatDateTime(iv.created_at))}</td>
          <td>${escapeHtml(iv.intervention_type === "diet_change" ? "Cambio Dieta" : "Promemoria")}</td>
          <td><span class="badge ${iv.cause === "model_error" ? "badge-orange" : "badge-red"}">${escapeHtml(
            iv.cause === "model_error" ? "Errore Modello" : "Comportamento Paziente"
          )}</span></td>
          <td>${escapeHtml(iv.notes)}</td>
        </tr>`
      )
      .join("");
  }
}

function renderDeviations(deviations) {
  const body = document.getElementById("deviationsTable");
  if (deviations.length === 0) {
    body.innerHTML = '<tr><td colspan="5" class="muted">Nessuna previsione con valore misurato nel periodo.</td></tr>';
    return;
  }
  // Più recenti in alto; le deviazioni significative sono evidenziate (RF11).
  body.innerHTML = [...deviations]
    .reverse()
    .map((v) => {
      const sign = v.deviation_mmol >= 0 ? "+" : "";
      const badge = v.significant
        ? `<span class="badge badge-red">${v.deviation_mmol >= 0 ? "Sovrastima" : "Sottostima"} significativa</span>`
        : '<span class="badge badge-green">Nella tolleranza</span>';
      return `
        <tr class="${v.significant ? "row-alert" : ""}">
          <td>${escapeHtml(formatDateTime(v.target_at))}</td>
          <td>${escapeHtml(v.forecasted_glucose_mmol.toFixed(2))} mmol/L</td>
          <td>${escapeHtml(v.actual_glucose_30m_mmol.toFixed(2))} mmol/L</td>
          <td>${escapeHtml(sign + v.deviation_mmol.toFixed(2))} mmol/L</td>
          <td>${badge}</td>
        </tr>`;
    })
    .join("");
}

function renderPendingFlags(flags) {
  const body = document.getElementById("pendingFlagsTable");
  document.getElementById("reviewAllFlagsBtn").classList.toggle("hidden", flags.length === 0);
  if (flags.length === 0) {
    body.innerHTML = '<tr><td colspan="6" class="muted">Nessuna segnalazione da rivedere.</td></tr>';
    return;
  }
  body.innerHTML = flags
    .map((f) => {
      const style = outcomeStyle(f.outcome_code);
      const fmt = (v) => (v === null || v === undefined ? "n/d" : `${v.toFixed(2)} mmol/L`);
      return `
        <tr>
          <td>${escapeHtml(formatDateTime(f.declared_at))}</td>
          <td>${escapeHtml(String(f.carbs_g))} g</td>
          <td>${escapeHtml(fmt(f.current_glucose_mmol))}</td>
          <td>${escapeHtml(fmt(f.forecasted_glucose_mmol))}</td>
          <td><span class="badge ${escapeHtml(style.badge)}">${escapeHtml(style.label)}</span></td>
          <td><button type="button" class="btn btn-secondary btn-sm" data-meal-id="${Number(f.id)}">Vista</button></td>
        </tr>`;
    })
    .join("");
  body.querySelectorAll("button[data-meal-id]").forEach((btn) => {
    btn.addEventListener("click", () => reviewFlags([Number(btn.dataset.mealId)]));
  });
}

async function reviewFlags(mealIds) {
  if (!selectedPatientId) return;
  const msg = document.getElementById("flagsMsg");
  try {
    const res = await apiFetch(`/api/doctor/patients/${selectedPatientId}/flags/review`, {
      method: "POST",
      body: JSON.stringify(mealIds ? { meal_ids: mealIds } : {}),
    });
    msg.className = "banner banner-green";
    msg.textContent = `Segnalazioni segnate come viste: ${res.reviewed}. Ancora da rivedere: ${res.pending_flags_count}.`;
    msg.classList.remove("hidden");
    await loadPatientsList(false);
  } catch (err) {
    msg.className = "banner banner-red";
    msg.textContent = err.message;
    msg.classList.remove("hidden");
  }
}

/** Il paziente ha revocato il consenso: da ora nessun nuovo dato, cancellazione entro un giorno. */
async function onWithdrawConsent() {
  if (!selectedPatientId) return;
  const ok = window.confirm(
    "Registrare la revoca del consenso? Da subito i dati del paziente non vengono più raccolti " +
      "ed entro un giorno vengono cancellati tutti, account compreso. L'operazione non è reversibile."
  );
  if (!ok) return;
  try {
    await apiFetch(`/api/doctor/patients/${selectedPatientId}/consent-withdrawal`, { method: "POST" });
    await loadPatientsList();
  } catch (err) {
    window.alert(err.message);
  }
}

async function onRegisterPatient(e) {
  e.preventDefault();
  const msgBox = document.getElementById("registerMsg");
  msgBox.classList.add("hidden");
  try {
    const created = await apiFetch("/api/doctor/patients", {
      method: "POST",
      body: JSON.stringify({
        full_name: document.getElementById("regFullName").value.trim(),
        username: document.getElementById("regUsername").value.trim(),
        email: document.getElementById("regEmail").value.trim(),
        patient_code: document.getElementById("regCode").value.trim(),
        diet_carb_limit_g: parseFloat(document.getElementById("regDiet").value),
        consent_confirmed: document.getElementById("regConsent").checked,
      }),
    });
    // La password temporanea è generata dal server e mostrata una sola volta (N3).
    msgBox.className = "banner banner-green";
    msgBox.innerHTML =
      `Paziente ${escapeHtml(created.full_name)} registrato. ` +
      `Password temporanea (mostrata una sola volta, comunicala al paziente): ` +
      `<strong>${escapeHtml(created.temporary_password)}</strong>. ` +
      `Il paziente dovrà cambiarla al primo accesso.`;
    msgBox.classList.remove("hidden");
    selectedPatientId = created.patient_id;
    e.target.reset();
    await loadPatientsList(false);
  } catch (err) {
    msgBox.className = "banner banner-red";
    msgBox.textContent = err.message;
    msgBox.classList.remove("hidden");
  }
}

async function onUpdateDiet(e) {
  e.preventDefault();
  if (!selectedPatientId) return;
  const msg = document.getElementById("dietMsg");
  try {
    await apiFetch(`/api/doctor/patients/${selectedPatientId}/diet`, {
      method: "PATCH",
      body: JSON.stringify({
        diet_carb_limit_g: parseFloat(document.getElementById("dietCarbLimit").value),
        target_min_mmol: parseFloat(document.getElementById("dietMinMmol").value),
        target_max_mmol: parseFloat(document.getElementById("dietMaxMmol").value),
      }),
    });
    msg.className = "banner banner-green";
    msg.textContent = "Dieta aggiornata con successo.";
    msg.classList.remove("hidden");
    await loadPatientsList(false);
  } catch (err) {
    msg.className = "banner banner-red";
    msg.textContent = err.message;
    msg.classList.remove("hidden");
  }
}

async function onCreateIntervention(e) {
  e.preventDefault();
  if (!selectedPatientId) return;
  const msg = document.getElementById("ivMsg");
  const ivType = document.getElementById("ivType").value;
  const newDietRaw = document.getElementById("ivNewDiet").value;
  try {
    await apiFetch(`/api/doctor/patients/${selectedPatientId}/interventions`, {
      method: "POST",
      body: JSON.stringify({
        intervention_type: ivType,
        cause: document.getElementById("ivCause").value,
        notes: document.getElementById("ivNotes").value.trim(),
        new_diet_carb_limit_g: ivType === "diet_change" && newDietRaw ? parseFloat(newDietRaw) : null,
      }),
    });
    msg.className = "banner banner-green";
    msg.textContent = "Intervento clinico registrato.";
    msg.classList.remove("hidden");
    document.getElementById("ivNotes").value = "";
    await loadPatientsList(false);
  } catch (err) {
    msg.className = "banner banner-red";
    msg.textContent = err.message;
    msg.classList.remove("hidden");
  }
}
