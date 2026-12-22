(function () {
  "use strict";

  const buttons = document.querySelectorAll("[data-stranger-search]");
  const token = localStorage.getItem("token");
  const api = window.APP_CONFIG?.API_BASE;
  if (!buttons.length || !window.chatGuestId || !token || !api) return;

  const dialog = document.createElement("dialog");
  dialog.className = "app-dialog-sheet conversation-dialog";
  dialog.setAttribute("aria-labelledby", "stranger-search-title");
  dialog.innerHTML =
    '<h2 id="stranger-search-title">Chat with a stranger</h2>' +
    '<p class="stranger-search-status" role="status"></p>' +
    '<form method="dialog" class="app-dialog-actions">' +
    '<button class="btn-ghost" type="submit">Cancel</button>' +
    '<button class="btn-ghost stranger-search-retry" type="button" hidden>Retry</button></form>';
  document.body.appendChild(dialog);

  const status = dialog.querySelector("[role=status]");
  const closeButton = dialog.querySelector('button[type="submit"]');
  const retryButton = dialog.querySelector(".stranger-search-retry");
  const headers = { Authorization: `Bearer ${token}`, "Content-Type": "application/json" };
  let currentSearch = null;
  let previousGroup = null;

  function cancel(search) {
    clearTimeout(search.timer);
    return fetch(`${api}/strangers/search/${search.id}`, { method: "DELETE", headers }).catch(() => {});
  }

  function finishSearch(search, message, canRetry = false) {
    currentSearch = null;
    cancel(search);
    status.classList.remove("is-searching");
    status.textContent = message;
    closeButton.textContent = "Close";
    retryButton.textContent = "Retry";
    retryButton.hidden = !canRetry;
    if (canRetry) retryButton.focus();
  }

  function showMatch(groupId) {
    currentSearch = null;
    status.classList.remove("is-searching");
    status.textContent = "Stranger found";
    closeButton.textContent = "Open chat";
    retryButton.hidden = true;
    const timer = setTimeout(() => dialog.close(), 1500);
    dialog.addEventListener("close", () => {
      clearTimeout(timer);
      window.location.assign(`/console/chat?group=${encodeURIComponent(groupId)}`);
    }, { once: true });
  }

  dialog.addEventListener("close", () => {
    if (!currentSearch) return;
    const search = currentSearch;
    currentSearch = null;
    cancel(search);
  });

  async function poll(search, start) {
    if (currentSearch !== search) return;
    try {
      if (start) await window.chatDeviceEncryption();
      if (currentSearch !== search) return;
      const response = await fetch(`${api}/strangers/search`, {
        method: "POST",
        headers,
        body: JSON.stringify({ search_id: search.id, start, previous_group_id: search.previous }),
      });
      const result = await response.json();
      if (currentSearch !== search) {
        cancel(search);
        return;
      }
      if (response.status === 404) {
        throw new Error("Stranger matching is unavailable on this server.");
      }
      if (!response.ok) throw new Error(typeof result.detail === "string" ? result.detail : "Could not start the search.");
      if (result.status === "matched") {
        showMatch(result.group_id);
        return;
      }
      if (result.status === "expired") {
        finishSearch(search, "No stranger joined in time.", true);
        return;
      }
      if (result.status !== "waiting") throw new Error("The search ended. Start a new search to try again.");
      search.timer = setTimeout(() => poll(search, false), 1800 + Math.random() * 400);
    } catch (error) {
      if (currentSearch !== search) return;
      finishSearch(search, error.message || "Could not find a chat.");
    }
  }

  function startSearch(previous) {
    if (currentSearch) return;
    previousGroup = previous;
    const search = { id: crypto.randomUUID(), previous, timer: null };
    currentSearch = search;
    status.textContent = "Searching";
    status.classList.add("is-searching");
    retryButton.hidden = true;
    closeButton.textContent = "Cancel";
    if (!dialog.open) dialog.showModal();
    closeButton.focus();
    poll(search, true);
  }

  retryButton.addEventListener("click", () => {
    if (dialog.open && !retryButton.hidden) startSearch(previousGroup);
  });

  window.addEventListener("chat:stranger-left", (event) => {
    const groupId = event.detail.groupId;
    if (dialog.open || currentSearch || previousGroup === groupId) return;
    previousGroup = groupId;
    status.classList.remove("is-searching");
    status.textContent = "Stranger left. Find someone else to chat with?";
    closeButton.textContent = "Close";
    retryButton.textContent = "Find next stranger";
    retryButton.hidden = false;
    dialog.showModal();
    retryButton.focus();
  });

  buttons.forEach((button) => {
    if (button.id !== "next-stranger") button.hidden = false;
    button.addEventListener("click", () => {
      if (dialog.open) return;
      startSearch(Number(button.dataset.previousGroup) || null);
    });
  });
})();
