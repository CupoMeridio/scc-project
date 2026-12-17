document.addEventListener("DOMContentLoaded", async () => {
  const user = await fetchCurrentUser();
  if (!user) {
    window.location.href = "/index.html";
    return;
  }
  // A user who does not have to change the password goes back to their own area.
  if (!user.must_change_password) {
    window.location.href = ROLE_HOME[user.role] || "/index.html";
    return;
  }

  const form = document.getElementById("changePasswordForm");
  const errBox = document.getElementById("changePasswordError");
  const oldInput = document.getElementById("oldPassword");
  const newInput = document.getElementById("newPassword");
  const confirmInput = document.getElementById("confirmPassword");

  form.addEventListener("submit", async (e) => {
    e.preventDefault();
    errBox.classList.add("hidden");

    if (newInput.value !== confirmInput.value) {
      showError(errBox, "The confirmation does not match the new password.");
      return;
    }

    try {
      await apiFetch("/api/auth/change-password", {
        method: "POST",
        body: JSON.stringify({
          old_password: oldInput.value,
          new_password: newInput.value,
        }),
      });
      window.location.href = ROLE_HOME[user.role] || "/index.html";
    } catch (err) {
      showError(errBox, err.message);
    }
  });
});
