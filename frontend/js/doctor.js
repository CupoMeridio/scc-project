let doctorChart = null;
let selectedPatientId = null;
// Patients who withdrew consent (from the list): the withdrawal button is hidden for them.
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
  document.getElementById("replaceDeviceBtn").addEventListener("click", onReplaceDevice);
  document.getElementById("revokeDeviceBtn").addEventListener("click", onRevokeDevice);

  await loadPatientsList(true);
});

async function loadPatientsList(selectFirst = false) {
  const patients = await apiFetch("/api/doctor/patients");
  withdrawnPatientIds = new Set(patients.filter((p) => p.consent_withdrawn).map((p) => p.patient_id));
  const listEl = document.getElementById("patientsList");

  if (patients.length === 0) {
    listEl.innerHTML = '<p class="muted">No patient assigned.</p>';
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
          <span class="muted">${p.consent_withdrawn ? "Consent withdrawn: data being deleted" : escapeHtml(p.status_summary)}</span>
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

  document.getElementById("detailName").textContent = `${d.full_name} (Code ${d.patient_code})`;
  document.getElementById("detailMeta").textContent =
    `Email: ${d.email} | Current diet: ${d.diet_carb_limit_g} g | Target: ${d.target_min_mmol}–${d.target_max_mmol} mmol/L | ` +
    `Meals above diet: ${d.trends.above_diet_meals_pct}% | Regularity: ${d.trends.meal_regularity_per_day} meals/day`;

  const withdrawn = withdrawnPatientIds.has(patientId);
  document.getElementById("withdrawConsentBtn").classList.toggle("hidden", withdrawn);
  document.getElementById("replaceDeviceBtn").classList.toggle("hidden", withdrawn);
  document.getElementById("revokeDeviceBtn").classList.toggle("hidden", withdrawn);
  document.getElementById("deviceMsg").classList.add("hidden");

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
    `<strong>Trends of the period (RF12):</strong><ul class="trend-list">` +
    t.detected_trends.map((x) => `<li>${escapeHtml(x.label)}</li>`).join("") +
    `</ul>` +
    `<strong>Model:</strong> ${escapeHtml(t.model_bias_label)} ` +
    `(mean error ${hasMeanErr ? `${meanErr >= 0 ? "+" : ""}${meanErr.toFixed(2)}` : "n/a"} mmol/L, ` +
    `significant deviations ${t.significant_deviations_count} out of ${t.evaluated_predictions} verifiable forecasts) — ` +
    `Hypo/hyper flags in the period: <strong>${t.flagged_events_count}</strong>.`;

  const sampled = downsampleReadings(d.readings);
  // The +30 min forecasts are the real values the model produced when the meal
  // was declared (RF10).
  const predicted = alignMealForecasts(sampled, d.meals);
  const significant = alignSignificantDeviations(sampled, d.deviations);

  doctorChart = renderGlucoseChart("doctorChart", doctorChart, sampled, [
    {
      label: "Measured CGM (mmol/L)",
      data: sampled.map((r) => r.glucose_mmol),
      borderColor: "#162231",
      tension: 0.25,
      pointRadius: 2,
    },
    {
      label: "Predicted +30m (mmol/L)",
      data: predicted,
      borderColor: "#145da0",
      tension: 0.25,
      pointRadius: 2,
    },
    {
      label: "Significant deviation (RF11)",
      data: significant,
      borderColor: "#dc2626",
      backgroundColor: "#dc2626",
      showLine: false,
      pointRadius: 6,
      pointStyle: "rectRot",
    },
    {
      label: "Target Max Threshold",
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
    ivBody.innerHTML = '<tr><td colspan="4" class="muted">No intervention recorded for this patient.</td></tr>';
  } else {
    ivBody.innerHTML = d.interventions
      .map(
        (iv) => `
        <tr>
          <td>${escapeHtml(formatDateTime(iv.created_at))}</td>
          <td>${escapeHtml(iv.intervention_type === "diet_change" ? "Diet Change" : "Reminder")}</td>
          <td><span class="badge ${iv.cause === "model_error" ? "badge-orange" : "badge-red"}">${escapeHtml(
            iv.cause === "model_error" ? "Model Error" : "Patient Behaviour"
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
    body.innerHTML = '<tr><td colspan="5" class="muted">No forecast with a measured value in the period.</td></tr>';
    return;
  }
  // Most recent first; significant deviations are highlighted (RF11).
  body.innerHTML = [...deviations]
    .reverse()
    .map((v) => {
      const sign = v.deviation_mmol >= 0 ? "+" : "";
      const badge = v.significant
        ? `<span class="badge badge-red">Significant ${v.deviation_mmol >= 0 ? "overestimate" : "underestimate"}</span>`
        : '<span class="badge badge-green">Within tolerance</span>';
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
    body.innerHTML = '<tr><td colspan="6" class="muted">No flag to review.</td></tr>';
    return;
  }
  body.innerHTML = flags
    .map((f) => {
      const style = outcomeStyle(f.outcome_code);
      const fmt = (v) => (v === null || v === undefined ? "n/a" : `${v.toFixed(2)} mmol/L`);
      return `
        <tr>
          <td>${escapeHtml(formatDateTime(f.declared_at))}</td>
          <td>${escapeHtml(String(f.carbs_g))} g</td>
          <td>${escapeHtml(fmt(f.current_glucose_mmol))}</td>
          <td>${escapeHtml(fmt(f.forecasted_glucose_mmol))}</td>
          <td><span class="badge ${escapeHtml(style.badge)}">${escapeHtml(style.label)}</span></td>
          <td><button type="button" class="btn btn-secondary btn-sm" data-meal-id="${Number(f.id)}">Mark reviewed</button></td>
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
    msg.textContent = `Flags marked as reviewed: ${res.reviewed}. Still to review: ${res.pending_flags_count}.`;
    msg.classList.remove("hidden");
    await loadPatientsList(false);
  } catch (err) {
    msg.className = "banner banner-red";
    msg.textContent = err.message;
    msg.classList.remove("hidden");
  }
}

/** The patient withdrew consent: from now on no new data, deletion within one day. */
async function onWithdrawConsent() {
  if (!selectedPatientId) return;
  const ok = window.confirm(
    "Record the consent withdrawal? From now on the patient's data are no longer collected " +
      "and within one day they are all deleted, account included. The operation cannot be undone."
  );
  if (!ok) return;
  try {
    await apiFetch(`/api/doctor/patients/${selectedPatientId}/consent-withdrawal`, { method: "POST" });
    await loadPatientsList();
  } catch (err) {
    window.alert(err.message);
  }
}

/** HTML of a device token shown only once, to be entered in the patient's CGM device. */
function deviceTokenHtml(token, expiresAt) {
  const expiry = new Date(expiresAt).toLocaleString("en-GB");
  return (
    `CGM device token (shown only once, enter it in the patient's device; the device renews it ` +
    `before ${escapeHtml(expiry)}):<code class="token-box">${escapeHtml(token)}</code>`
  );
}

/** Lost or replaced device: the old one is revoked and the new one receives its first token. */
async function onReplaceDevice() {
  if (!selectedPatientId) return;
  const ok = window.confirm(
    "Associate a new CGM device with the patient? The current device is revoked: " +
      "its samples are discarded from now on."
  );
  if (!ok) return;
  const msgBox = document.getElementById("deviceMsg");
  try {
    const res = await apiFetch(`/api/doctor/patients/${selectedPatientId}/device`, { method: "POST" });
    msgBox.className = "banner banner-green";
    msgBox.innerHTML = `New device associated. ${deviceTokenHtml(res.device_token, res.device_token_expires_at)}`;
  } catch (err) {
    msgBox.className = "banner banner-red";
    msgBox.textContent = err.message;
  }
  msgBox.classList.remove("hidden");
}

/** Lost device without a replacement yet: its association is removed. */
async function onRevokeDevice() {
  if (!selectedPatientId) return;
  const ok = window.confirm(
    "Revoke the patient's CGM device? Its samples are discarded from now on and it can no longer " +
      "renew its token. Use \"Replace the CGM device\" to associate a new one."
  );
  if (!ok) return;
  const msgBox = document.getElementById("deviceMsg");
  try {
    await apiFetch(`/api/doctor/patients/${selectedPatientId}/device/revoke`, { method: "POST" });
    msgBox.className = "banner banner-orange";
    msgBox.textContent = "Device revoked: its samples are no longer stored.";
  } catch (err) {
    msgBox.className = "banner banner-red";
    msgBox.textContent = err.message;
  }
  msgBox.classList.remove("hidden");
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
    // The temporary password and the device token are generated by the server and shown only once (N3).
    msgBox.className = "banner banner-green";
    msgBox.innerHTML =
      `Patient ${escapeHtml(created.full_name)} registered. ` +
      `Temporary password (shown only once, give it to the patient): ` +
      `<strong>${escapeHtml(created.temporary_password)}</strong>. ` +
      `The patient will have to change it at the first sign-in.<br>` +
      deviceTokenHtml(created.device_token, created.device_token_expires_at);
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
    msg.textContent = "Diet updated successfully.";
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
    msg.textContent = "Clinical intervention recorded.";
    msg.classList.remove("hidden");
    document.getElementById("ivNotes").value = "";
    await loadPatientsList(false);
  } catch (err) {
    msg.className = "banner banner-red";
    msg.textContent = err.message;
    msg.classList.remove("hidden");
  }
}
