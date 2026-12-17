document.addEventListener("DOMContentLoaded", async () => {
  const user = await fetchCurrentUser();
  if (!user) {
    window.location.href = "/index.html";
    return;
  }
  if (redirectToPendingStep(user)) return;

  const home = ROLE_HOME[user.role] || "/index.html";
  const intro = document.getElementById("mfaIntro");
  const errBox = document.getElementById("mfaError");
  const homeLink = document.getElementById("homeLink");
  homeLink.href = home;

  if (user.totp_enabled) {
    document.getElementById("activeSection").classList.remove("hidden");
    homeLink.classList.remove("hidden");
    if (user.role === "patient") {
      intro.textContent = "At login, after the password, you are asked for the app code.";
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
          showError(errBox, err.message);
        }
      });
    } else {
      intro.textContent = "For your role the second factor is mandatory and always stays active.";
    }
    return;
  }

  intro.textContent = user.mfa_setup_required
    ? "For your role the second factor is mandatory: activate it to access your area."
    : "Optional: it protects your account even if someone finds out the password.";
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
      showError(errBox, err.message);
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
      showError(errBox, err.message);
    }
  });
});
