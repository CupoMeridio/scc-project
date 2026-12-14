document.addEventListener("DOMContentLoaded", async () => {
  const existingUser = await fetchCurrentUser();
  if (existingUser && ROLE_HOME[existingUser.role]) {
    if (redirectIfPasswordChangeRequired(existingUser)) return;
    window.location.href = ROLE_HOME[existingUser.role];
    return;
  }

  const form = document.getElementById("loginForm");
  const errBox = document.getElementById("loginError");
  const userInput = document.getElementById("username");
  const passInput = document.getElementById("password");
  const totpForm = document.getElementById("totpForm");
  const totpInput = document.getElementById("totpCode");

  const enter = (user) => {
    if (redirectIfPasswordChangeRequired(user)) return;
    window.location.href = ROLE_HOME[user.role] || "/index.html";
  };
  const showError = (err) => {
    errBox.textContent = err.message;
    errBox.classList.remove("hidden");
  };

  form.addEventListener("submit", async (e) => {
    e.preventDefault();
    errBox.classList.add("hidden");
    try {
      const data = await apiFetch("/api/auth/login", {
        method: "POST",
        body: JSON.stringify({
          username: userInput.value.trim(),
          password: passInput.value,
        }),
      });
      if (data.mfa_required) {
        // Password corretta: serve il codice TOTP (il server ha lasciato un cookie breve).
        form.classList.add("hidden");
        totpForm.classList.remove("hidden");
        totpInput.focus();
        return;
      }
      enter(data.user);
    } catch (err) {
      showError(err);
    }
  });

  totpForm.addEventListener("submit", async (e) => {
    e.preventDefault();
    errBox.classList.add("hidden");
    try {
      const data = await apiFetch("/api/auth/login/totp", {
        method: "POST",
        body: JSON.stringify({ code: totpInput.value.trim() }),
      });
      enter(data.user);
    } catch (err) {
      totpInput.value = "";
      showError(err);
    }
  });
});
