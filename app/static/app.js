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

const demoButton = document.querySelector("[data-demo-check]");
if (demoButton) {
  demoButton.hidden = false;
  demoButton.addEventListener("click", () => {
    document.querySelector("[data-demo-days]").textContent = "7-day streak";
    document.querySelector(".sample-today").textContent = "✓";
    document.querySelector(".sample-card").classList.add("sample-complete");
    document.querySelector("[data-demo-status]").textContent = "Both checked in. Day complete!";
    demoButton.textContent = "Checked in";
    demoButton.disabled = true;
  });
}

const goalIdeas = document.querySelector(".goal-ideas");
if (goalIdeas) {
  goalIdeas.hidden = false;
  const goalInput = document.getElementById("goal");
  goalIdeas.addEventListener("click", (event) => {
    const idea = event.target.closest("[data-goal-idea]");
    if (idea) {
      goalInput.value = idea.textContent;
      goalInput.focus();
    }
  });
}
