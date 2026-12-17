let patientChart = null;
let activeRange = "week";

document.addEventListener("DOMContentLoaded", async () => {
  if (!(await requireAuth("patient"))) return;

  await loadSummary();
  await loadHistory(activeRange);

  document.querySelectorAll("#rangeButtons button").forEach((btn) => {
    btn.addEventListener("click", async () => {
      document.querySelectorAll("#rangeButtons button").forEach((b) => b.classList.remove("active"));
      btn.classList.add("active");
      activeRange = btn.dataset.range;
      await loadHistory(activeRange);
    });
  });

  document.getElementById("mealForm").addEventListener("submit", async (e) => {
    e.preventDefault();
    const box = document.getElementById("mealOutcomeBox");
    box.className = "banner banner-info";
    box.textContent = "Computing the +30 minute forecast...";
    box.classList.remove("hidden");

    try {
      const carbs_g = parseFloat(document.getElementById("carbsInput").value);
      const res = await apiFetch("/api/patient/meals", {
        method: "POST",
        body: JSON.stringify({ carbs_g }),
      });

      const style = outcomeStyle(res.outcome_code);
      box.className = `banner ${style.banner}`;
      // Null values (NO_RECENT_DATA outcome): no number is shown, only "n/a" (N5).
      const currentTxt =
        res.current_glucose_mmol_l !== null ? `${res.current_glucose_mmol_l.toFixed(2)} mmol/L` : "n/a";
      const forecastTxt =
        res.forecasted_glucose_mmol_l !== null
          ? `${res.forecasted_glucose_mmol_l.toFixed(2)} mmol/L (${res.forecasted_glucose_mg_dl.toFixed(0)} mg/dL)`
          : "n/a";
      box.innerHTML =
        `<strong>${escapeHtml(style.label)}</strong> — Current: ${currentTxt} | ` +
        `Forecast +30m: <strong>${forecastTxt}</strong><br>` +
        `${escapeHtml(res.outcome_message)}` +
        (res.doctor_flag ? "<br><em>Note: the event was silently flagged to your diabetologist.</em>" : "");

      await loadSummary();
      await loadHistory(activeRange);
    } catch (err) {
      box.className = "banner banner-red";
      box.textContent = err.message;
    }
  });
});

async function loadSummary() {
  const s = await apiFetch("/api/patient/summary");
  document.getElementById("kpiGlucose").textContent =
    s.latest_glucose_mmol !== null ? `${s.latest_glucose_mmol.toFixed(2)} mmol/L` : "N/A";
  document.getElementById("kpiGlucoseSub").textContent =
    s.latest_glucose_mg_dl !== null ? `${s.latest_glucose_mg_dl.toFixed(0)} mg/dL (${formatDateTime(s.latest_reading_at)})` : "No recent reading";
  document.getElementById("kpiDiet").textContent = `${s.diet_carb_limit_g.toFixed(0)} g`;
  document.getElementById("kpiDoctor").textContent = `Doctor: ${s.doctor_name}`;
  document.getElementById("kpiMeals").textContent = s.total_meals_recorded;
  document.getElementById("kpiFlags").textContent = s.flagged_events_count;
}

async function loadHistory(range) {
  const data = await apiFetch(`/api/patient/history?range=${encodeURIComponent(range)}`);

  const sampled = downsampleReadings(data.readings);
  // The +30 min forecasts are the real values the model produced when the meal
  // was declared (RF10).
  const predicted = alignMealForecasts(sampled, data.meals);

  patientChart = renderGlucoseChart("patientChart", patientChart, sampled, [
    {
      label: "Measured Glucose (mmol/L)",
      data: sampled.map((r) => r.glucose_mmol),
      borderColor: "#162231",
      backgroundColor: "rgba(22, 34, 49, 0.08)",
      tension: 0.25,
      pointRadius: 2,
    },
    {
      label: "Forecast +30 min (mmol/L)",
      data: predicted,
      borderColor: "#145da0",
      borderDash: [4, 4],
      tension: 0.25,
      pointRadius: 1,
    },
  ]);

  const tbody = document.getElementById("mealsTableBody");
  if (data.meals.length === 0) {
    tbody.innerHTML = '<tr><td colspan="6" class="muted">No meal recorded in this range.</td></tr>';
    return;
  }
  tbody.innerHTML = data.meals
    .map((m) => {
      const st = outcomeStyle(m.outcome_code);
      return `
        <tr>
          <td>${escapeHtml(formatDateTime(m.declared_at))}</td>
          <td>${m.carbs_g.toFixed(0)} g</td>
          <td>${m.current_glucose_mmol !== null ? `${m.current_glucose_mmol.toFixed(2)} mmol/L` : "n/a"}</td>
          <td>${m.forecasted_glucose_mmol !== null ? `${m.forecasted_glucose_mmol.toFixed(2)} mmol/L` : "n/a"}</td>
          <td><span class="badge ${st.badge}">${escapeHtml(st.label)}</span></td>
          <td>${m.doctor_flag ? '<span class="badge badge-red">Yes</span>' : "No"}</td>
        </tr>`;
    })
    .join("");
}
