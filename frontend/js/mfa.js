document.addEventListener("DOMContentLoaded", async () => {
  const user = await fetchCurrentUser();
  if (!user) {
    window.location.href = "/index.html";
    return;
  }
  if (user.must_change_password) {
    window.location.href = CHANGE_PASSWORD_PAGE;
    return;
  }

  const home = ROLE_HOME[user.role] || "/index.html";
  const intro = document.getElementById("mfaIntro");
  const errBox = document.getElementById("mfaError");
  const homeLink = document.getElementById("homeLink");
  const showError = (err) => {
    errBox.textContent = err.message;
    errBox.classList.remove("hidden");
  };
  homeLink.href = home;

  if (user.totp_enabled) {
    document.getElementById("activeSection").classList.remove("hidden");
    homeLink.classList.remove("hidden");
    if (user.role === "patient") {
      intro.textContent = "Al login, dopo la password, ti viene chiesto il codice dell'app.";
      const disableForm = document.getElementById("disableForm");
      disableForm.classList.remove("hidden");
      disableForm.addEventListener("submit", async (e) => {
        e.preventDefault();
        errBox.classList.add("hidden");
        try {
          await apiFetch("/api/auth/totp/disable", {
            method: "POST",
            body: JSON.stringify({
              password: document.getElementById("disablePassword").value,
              code: document.getElementById("disableCode").value.trim(),
            }),
          });
          window.location.reload();
        } catch (err) {
          showError(err);
        }
      });
    } else {
      intro.textContent = "Per il tuo ruolo il secondo fattore è obbligatorio e resta sempre attivo.";
    }
    return;
  }

  intro.textContent = user.mfa_setup_required
    ? "Per il tuo ruolo il secondo fattore è obbligatorio: attivalo per accedere alla tua area."
    : "Facoltativo: protegge il tuo account anche se qualcuno scopre la password.";
  if (!user.mfa_setup_required) homeLink.classList.remove("hidden");
  document.getElementById("enrollSection").classList.remove("hidden");

  const startBtn = document.getElementById("startEnrollBtn");
  startBtn.addEventListener("click", async () => {
    errBox.classList.add("hidden");
    try {
      const data = await apiFetch("/api/auth/totp/setup", { method: "POST" });
      document.getElementById("qrImage").src = data.qr_svg_data_uri;
      document.getElementById("manualSecret").textContent =
        new URL(data.otpauth_uri).searchParams.get("secret") || "";
      startBtn.classList.add("hidden");
      document.getElementById("qrBox").classList.remove("hidden");
      document.getElementById("activateCode").focus();
    } catch (err) {
      showError(err);
    }
  });

  document.getElementById("activateForm").addEventListener("submit", async (e) => {
    e.preventDefault();
    errBox.classList.add("hidden");
    try {
      await apiFetch("/api/auth/totp/activate", {
        method: "POST",
        body: JSON.stringify({ code: document.getElementById("activateCode").value.trim() }),
      });
      window.location.href = home;
    } catch (err) {
      showError(err);
    }
  });
});
