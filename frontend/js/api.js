/* Helper condivisi: sessione su cookie HttpOnly (nessun token in localStorage) e rendering sicuro */
const ROLE_HOME = {
  patient: "/patient.html",
  doctor: "/doctor.html",
  manager: "/manager.html",
};

const CHANGE_PASSWORD_PAGE = "/change-password.html";
const MFA_PAGE = "/mfa.html";
const PENDING_STEPS = {
  PASSWORD_CHANGE_REQUIRED: { page: CHANGE_PASSWORD_PAGE, message: "È necessario cambiare la password prima di continuare." },
  MFA_SETUP_REQUIRED: { page: MFA_PAGE, message: "Attiva il secondo fattore prima di continuare." },
};

/** Mostra un messaggio d'errore nel riquadro indicato. */
function showError(box, message) {
  box.textContent = message;
  box.classList.remove("hidden");
}

/**
 * Passi in sospeso dell'account, in ordine: cambio della password temporanea, poi
 * attivazione del secondo fattore (obbligatorio per medici e responsabile del centro).
 */
function redirectToPendingStep(user) {
  if (!user) return false;
  const here = window.location.pathname;
  if (user.must_change_password && here !== CHANGE_PASSWORD_PAGE) {
    window.location.href = CHANGE_PASSWORD_PAGE;
    return true;
  }
  if (!user.must_change_password && user.mfa_setup_required && here !== MFA_PAGE) {
    window.location.href = MFA_PAGE;
    return true;
  }
  return false;
}

async function logout() {
  try {
    await fetch("/api/auth/logout", {
      method: "POST",
      credentials: "same-origin",
    });
  } catch {
    // Anche in caso di errore di rete reindirizza al login
  }
  window.location.href = "/index.html";
}

let refreshInFlight = null;

/**
 * Rinnova la sessione con il refresh token (cookie HttpOnly). Una sola richiesta alla volta:
 * più chiamate scadute insieme aspettano lo stesso rinnovo, perché il refresh token è
 * monouso e un secondo uso farebbe chiudere la sessione. 409 = rinnovata da un'altra scheda.
 */
function refreshSession() {
  if (!refreshInFlight) {
    refreshInFlight = fetch("/api/auth/refresh", { method: "POST", credentials: "same-origin" })
      .then((res) => res.ok || res.status === 409)
      .catch(() => false)
      .finally(() => {
        refreshInFlight = null;
      });
  }
  return refreshInFlight;
}

/** Login e rinnovo rispondono 401 per credenziali o sessione non valide: niente rinnovo. */
function isLoginCall(path) {
  return path.startsWith("/api/auth/login") || path === "/api/auth/refresh";
}

/** fetch con la sessione: su 401 rinnova una volta e ripete la richiesta. */
async function fetchWithSession(path, init) {
  const res = await fetch(path, { ...init, credentials: "same-origin" });
  if (res.status !== 401 || isLoginCall(path)) return res;
  if (!(await refreshSession())) return res;
  return fetch(path, { ...init, credentials: "same-origin" });
}

async function fetchCurrentUser() {
  const res = await fetchWithSession("/api/auth/me", {});
  if (!res.ok) return null;
  return res.json();
}

async function requireAuth(expectedRole) {
  const user = await fetchCurrentUser();
  if (!user) {
    window.location.href = "/index.html";
    return null;
  }
  if (expectedRole && user.role !== expectedRole) {
    window.location.href = ROLE_HOME[user.role] || "/index.html";
    return null;
  }
  if (redirectToPendingStep(user)) return null;
  const userEl = document.getElementById("navUserName");
  if (userEl) userEl.textContent = user.full_name || user.username;
  const logoutBtn = document.getElementById("logoutBtn");
  if (logoutBtn) logoutBtn.addEventListener("click", logout);
  return user;
}

async function apiFetch(path, options = {}) {
  const headers = {
    "Content-Type": "application/json",
    ...(options.headers || {}),
  };
  const res = await fetchWithSession(path, { ...options, headers });
  if (res.status === 401 && !isLoginCall(path)) {
    window.location.href = "/index.html";
    throw new Error("Sessione non autenticata o scaduta");
  }
  const data = await res.json().catch(() => ({}));
  // Il server impone un passo in sospeso (cambio password, secondo fattore): pagina dedicata.
  const pending = res.status === 403 && data.detail && PENDING_STEPS[data.detail.code];
  if (pending) {
    window.location.href = pending.page;
    throw new Error(pending.message);
  }
  if (!res.ok) {
    const detail = data.detail;
    const message = typeof detail === "string" ? detail : (detail && detail.message) || `Errore HTTP ${res.status}`;
    throw new Error(message);
  }
  return data;
}

function escapeHtml(value) {
  return String(value ?? "")
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;")
    .replace(/'/g, "&#39;");
}

function formatDateTime(iso) {
  if (!iso) return "N/D";
  const d = new Date(iso);
  return d.toLocaleString("it-IT", {
    day: "2-digit",
    month: "2-digit",
    hour: "2-digit",
    minute: "2-digit",
  });
}

const FORECAST_HORIZON_MS = 30 * 60 * 1000;
const CHART_MAX_BUCKETS = 80;

/**
 * Riduce le letture CGM per il grafico senza perdere picchi e cali: divide la serie in
 * al più CHART_MAX_BUCKETS intervalli e di ognuno tiene la lettura minima e la massima,
 * in ordine di tempo. Un campionamento a passo fisso (una lettura ogni N) scarterebbe
 * proprio i valori estremi, cioè le ipoglicemie e le iperglicemie brevi.
 */
function downsampleReadings(readings, maxBuckets = CHART_MAX_BUCKETS) {
  if (readings.length <= maxBuckets * 2) return readings.slice();
  const size = Math.ceil(readings.length / maxBuckets);
  const out = [];
  for (let start = 0; start < readings.length; start += size) {
    let lo = readings[start];
    let hi = readings[start];
    for (const r of readings.slice(start, start + size)) {
      if (r.glucose_mmol < lo.glucose_mmol) lo = r;
      if (r.glucose_mmol > hi.glucose_mmol) hi = r;
    }
    if (lo === hi) out.push(lo);
    else if (new Date(lo.recorded_at) <= new Date(hi.recorded_at)) out.push(lo, hi);
    else out.push(hi, lo);
  }
  return out;
}

/** Grafico della glicemia comune a paziente e medico: distrugge il precedente e ne crea uno nuovo. */
function renderGlucoseChart(canvasId, previousChart, sampledReadings, datasets) {
  if (previousChart) previousChart.destroy();
  return new Chart(document.getElementById(canvasId).getContext("2d"), {
    type: "line",
    data: { labels: sampledReadings.map((r) => formatDateTime(r.recorded_at)), datasets },
    options: {
      responsive: true,
      maintainAspectRatio: false,
      scales: { y: { suggestedMin: 2, suggestedMax: 16 } },
    },
  });
}

/** Indice del punto campionato più vicino a `timeMs`, oppure -1 se fuori dall'intervallo del grafico. */
function nearestReadingIndex(times, timeMs) {
  if (times.length === 0 || timeMs < times[0] || timeMs > times[times.length - 1]) return -1;
  let bestIdx = -1;
  let bestDist = Infinity;
  for (let i = 0; i < times.length; i++) {
    const dist = Math.abs(times[i] - timeMs);
    if (dist < bestDist) {
      bestDist = dist;
      bestIdx = i;
    }
  }
  return bestIdx;
}

/**
 * Allinea le previsioni a +30 min dei pasti (dato reale del modello, RF10) ai punti del
 * grafico CGM campionati. Ogni previsione è posizionata all'istante a cui si riferisce,
 * cioè 30 minuti dopo il pasto, così si confronta con la glicemia misurata in quel momento (RF11).
 */
function alignMealForecasts(sampledReadings, meals) {
  const points = new Array(sampledReadings.length).fill(null);
  const times = sampledReadings.map((r) => new Date(r.recorded_at).getTime());
  for (const meal of meals || []) {
    if (meal.forecasted_glucose_mmol === null || meal.forecasted_glucose_mmol === undefined) continue;
    const idx = nearestReadingIndex(times, new Date(meal.declared_at).getTime() + FORECAST_HORIZON_MS);
    if (idx >= 0) points[idx] = meal.forecasted_glucose_mmol;
  }
  return points;
}

/**
 * RF11: posiziona le deviazioni significative (previsto vs misurato) sui punti del grafico,
 * all'istante a cui si riferisce la previsione.
 */
function alignSignificantDeviations(sampledReadings, deviations) {
  const points = new Array(sampledReadings.length).fill(null);
  const times = sampledReadings.map((r) => new Date(r.recorded_at).getTime());
  for (const dev of deviations || []) {
    if (!dev.significant) continue;
    const idx = nearestReadingIndex(times, new Date(dev.target_at).getTime());
    if (idx >= 0) points[idx] = dev.forecasted_glucose_mmol;
  }
  return points;
}

function outcomeStyle(code) {
  if (code === "PROCEED_REGULAR") {
    return { badge: "badge-green", banner: "banner-green", label: "Regolare" };
  }
  if (code === "PROCEED_WITH_WARNING") {
    return { badge: "badge-orange", banner: "banner-orange", label: "Avviso Dieta / Margine" };
  }
  if (code === "RISK_OF_HYPOGLYCEMIA") {
    return { badge: "badge-red", banner: "banner-red", label: "Rischio Ipoglicemia" };
  }
  if (code === "RISK_OF_HYPERGLYCEMIA") {
    return { badge: "badge-red", banner: "banner-red", label: "Rischio Iperglicemia" };
  }
  if (code === "NO_RECENT_DATA") {
    return { badge: "badge-orange", banner: "banner-orange", label: "Dati Sensore Non Recenti" };
  }
  return { badge: "badge-red", banner: "banner-red", label: "Esito Sconosciuto" };
}
