document.querySelectorAll("[data-copy-target]").forEach((button) => {
  button.addEventListener("click", async () => {
    const input = document.getElementById(button.dataset.copyTarget);
    if (!input) return;
    let copied = false;
    try {
      if (navigator.clipboard && navigator.clipboard.writeText) {
        await navigator.clipboard.writeText(input.value);
        copied = true;
      } else {
        input.select();
        copied = document.execCommand("copy");
      }
    } catch {
      input.focus();
      input.select();
    }
    const label = button.querySelector("span") || button;
    const original = label.textContent;
    label.textContent = copied ? "Copied!" : "Select & copy";
    const subject = button.dataset.copyLabel || "Invite link";
    document.getElementById("copy-status").textContent = copied
      ? subject + " copied."
      : "Select the link and copy it manually.";
    setTimeout(() => { label.textContent = original; }, 2500);
  });
});

document.querySelectorAll("[data-password-toggle]").forEach((button) => {
  button.addEventListener("click", () => {
    const input = document.getElementById(button.dataset.passwordToggle);
    const show = input.type === "password";
    input.type = show ? "text" : "password";
    button.textContent = show ? "Hide" : "Show";
    button.setAttribute("aria-pressed", String(show));
  });
});

document.querySelectorAll("form").forEach((form) => {
  form.addEventListener("submit", (event) => {
    // A named submit button must remain enabled until its value is serialized.
    if (event.submitter) setTimeout(() => { event.submitter.disabled = true; }, 0);
  });
});
window.addEventListener("pageshow", () => {
  document.querySelectorAll('button[type="submit"]').forEach((button) => {
    button.disabled = false;
  });
});
