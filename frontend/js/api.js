/* Shared helpers: session on an HttpOnly cookie (no token in localStorage) and safe rendering */
const ROLE_HOME = {
  patient: "/patient.html",
  doctor: "/doctor.html",
  manager: "/manager.html",
};

const CHANGE_PASSWORD_PAGE = "/change-password.html";
const MFA_PAGE = "/mfa.html";
const PENDING_STEPS = {
  PASSWORD_CHANGE_REQUIRED: { page: CHANGE_PASSWORD_PAGE, message: "You must change your password before continuing." },
  MFA_SETUP_REQUIRED: { page: MFA_PAGE, message: "Activate the second factor before continuing." },
};

/** Shows an error message in the given box. */
function showError(box, message) {
  box.textContent = message;
  box.classList.remove("hidden");
}

/**
 * Pending account steps, in order: change of the temporary password, then
 * activation of the second factor (mandatory for doctors and the center manager).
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
    // Redirect to the login even on a network error
  }
  window.location.href = "/index.html";
}

let refreshInFlight = null;

/**
 * Renews the session with the refresh token (HttpOnly cookie). One request at a time:
 * several calls that expire together wait for the same renewal, because the refresh token is
 * single-use and a second use would close the session. 409 = renewed by another tab.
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

/** Login and renewal answer 401 for invalid credentials or session: no renewal. */
function isLoginCall(path) {
  return path.startsWith("/api/auth/login") || path === "/api/auth/refresh";
}

/** fetch with the session: on 401 it renews once and repeats the request. */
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
    throw new Error("Session not authenticated or expired");
  }
  const data = await res.json().catch(() => ({}));
  // The server requires a pending step (password change, second factor): dedicated page.
  const pending = res.status === 403 && data.detail && PENDING_STEPS[data.detail.code];
  if (pending) {
    window.location.href = pending.page;
    throw new Error(pending.message);
  }
  if (!res.ok) {
    const detail = data.detail;
    const message = typeof detail === "string" ? detail : (detail && detail.message) || `HTTP error ${res.status}`;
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
  if (!iso) return "N/A";
  const d = new Date(iso);
  return d.toLocaleString("en-GB", {
    day: "2-digit",
    month: "2-digit",
    hour: "2-digit",
    minute: "2-digit",
  });
}

const FORECAST_HORIZON_MS = 30 * 60 * 1000;
const CHART_MAX_BUCKETS = 80;

/**
 * Reduces the CGM readings for the chart without losing peaks and dips: it splits the series into
 * at most CHART_MAX_BUCKETS intervals and keeps the minimum and maximum reading of each,
 * in time order. Fixed-step sampling (one reading every N) would discard exactly
 * the extreme values, that is the short hypoglycemias and hyperglycemias.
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

/** Glucose chart shared by patient and doctor: destroys the previous one and creates a new one. */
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

/** Index of the sampled point closest to `timeMs`, or -1 if outside the chart range. */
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
 * Aligns the +30 min meal forecasts (real model output, RF10) with the sampled points of the
 * CGM chart. Each forecast is placed at the instant it refers to,
 * that is 30 minutes after the meal, so it can be compared with the glucose measured at that moment (RF11).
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
 * RF11: places the significant deviations (predicted vs measured) on the chart points,
 * at the instant the forecast refers to.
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
    return { badge: "badge-green", banner: "banner-green", label: "Regular" };
  }
  if (code === "PROCEED_WITH_WARNING") {
    return { badge: "badge-orange", banner: "banner-orange", label: "Diet / Margin Warning" };
  }
  if (code === "RISK_OF_HYPOGLYCEMIA") {
    return { badge: "badge-red", banner: "banner-red", label: "Hypoglycemia Risk" };
  }
  if (code === "RISK_OF_HYPERGLYCEMIA") {
    return { badge: "badge-red", banner: "banner-red", label: "Hyperglycemia Risk" };
  }
  if (code === "NO_RECENT_DATA") {
    return { badge: "badge-orange", banner: "banner-orange", label: "Sensor Data Not Recent" };
  }
  return { badge: "badge-red", banner: "banner-red", label: "Unknown Outcome" };
}
