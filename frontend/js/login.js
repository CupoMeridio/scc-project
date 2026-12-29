document.addEventListener("DOMContentLoaded", async () => {
  const existingUser = await fetchCurrentUser();
  if (existingUser && ROLE_HOME[existingUser.role]) {
    if (redirectToPendingStep(existingUser)) return;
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
    if (redirectToPendingStep(user)) return;
    window.location.href = ROLE_HOME[user.role] || "/index.html";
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
        // Correct password: the TOTP code is needed (the server has set a short-lived cookie).
        form.classList.add("hidden");
        totpForm.classList.remove("hidden");
        totpInput.focus();
        return;
      }
      enter(data.user);
    } catch (err) {
      showError(errBox, err.message);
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
      showError(errBox, err.message);
    }
  });
});
