document.querySelectorAll("[data-recap-share]").forEach((button) => {
  button.addEventListener("click", async () => {
    const url = button.dataset.recapShare;
    const status = document.getElementById("recap-share-status");
    if (navigator.share) {
      try {
        await navigator.share({title: "Our PairStreak recap", text: "A little progress, together.", url});
        status.textContent = "Recap ready to share.";
        return;
      } catch (error) {
        if (error.name === "AbortError") return;
        status.textContent = error.message;
      }
    }
    try {
      await navigator.clipboard.writeText(url);
      status.textContent = "Link copied. Paste it into your chat.";
    } catch {
      document.getElementById("recap-share-link").select();
      status.textContent = "Select and copy the link below.";
    }
  });
});
