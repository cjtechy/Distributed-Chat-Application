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
    '<div class="chat-feedback" hidden>' +
    '<fieldset><legend>How was that chat?</legend>' +
    '<button type="button" data-rating="positive" aria-label="Thumbs up">👍</button>' +
    '<button type="button" data-rating="negative" aria-label="Thumbs down">👎</button></fieldset>' +
    '<p class="chat-feedback-status" role="status"></p>' +
    '<form class="chat-feedback-comment">' +
    '<label for="chat-feedback-comment-text">Send a note to the developer (optional)</label>' +
    '<textarea id="chat-feedback-comment-text" maxlength="1000" rows="3" placeholder="What should we know?"></textarea>' +
    '<button class="btn-ghost" type="submit">Send note</button>' +
    '<p class="chat-feedback-comment-status" role="status"></p></form></div>' +
    '<form method="dialog" class="app-dialog-actions">' +
    '<button class="btn-ghost" type="submit">Cancel</button>' +
    '<button class="btn-ghost stranger-search-retry" type="button" hidden>Retry</button></form>';
  document.body.appendChild(dialog);

  const status = dialog.querySelector("[role=status]");
  const closeButton = dialog.querySelector(".app-dialog-actions button[type='submit']");
  const retryButton = dialog.querySelector(".stranger-search-retry");
  const feedback = dialog.querySelector(".chat-feedback");
  const ratingControls = feedback.querySelector("fieldset");
  const ratingStatus = feedback.querySelector(".chat-feedback-status");
  const feedbackCommentForm = feedback.querySelector(".chat-feedback-comment");
  const feedbackCommentInput = feedback.querySelector("#chat-feedback-comment-text");
  const feedbackCommentButton = feedbackCommentForm.querySelector('button[type="submit"]');
  const feedbackCommentStatus = feedback.querySelector(".chat-feedback-comment-status");
  const headers = { Authorization: `Bearer ${token}`, "Content-Type": "application/json" };
  let currentSearch = null;
  let previousGroup = null;
  let feedbackOffer = null;
  let roomEnded = false;
  let matchedGroup = null;
  let matchTimer;

  function cancel(search) {
    clearTimeout(search.timer);
    return fetch(`${api}/strangers/search/${search.id}`, { method: "DELETE", headers }).catch(() => {});
  }

  function finishSearch(search, message, canRetry = false) {
    currentSearch = null;
    clearTimeout(search.timer);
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
    matchedGroup = groupId;
    const commentPending = feedbackCommentInput.value.trim() && !feedbackOffer?.commentSubmitted;
    if (feedback.hidden || ((feedbackOffer?.rated || feedbackOffer?.commentSubmitted) && !commentPending)) {
      matchTimer = setTimeout(() => dialog.close(), 1500);
    }
  }

  dialog.addEventListener("close", () => {
    if (matchedGroup !== null) {
      clearTimeout(matchTimer);
      window.location.assign(`/console/chat?group=${encodeURIComponent(matchedGroup)}`);
      return;
    }
    if (currentSearch) {
      const search = currentSearch;
      currentSearch = null;
      cancel(search);
    }
    if (roomEnded) window.location.replace("/console");
  });

  ratingControls.addEventListener("click", async (event) => {
    const button = event.target.closest("[data-rating]");
    const offer = feedbackOffer;
    if (!button || !offer || offer.rated || ratingControls.disabled) return;
    ratingControls.disabled = true;
    ratingStatus.textContent = "Saving feedback…";
    try {
      const response = await fetch(`${api}/strangers/${offer.groupId}/feedback`, {
        method: "POST",
        headers,
        body: JSON.stringify({ feedback_round: offer.feedbackRound, positive: button.dataset.rating === "positive" }),
      });
      if (!response.ok) throw new Error("Could not save feedback. Try again.");
      offer.rated = true;
      ratingControls.hidden = true;
      ratingStatus.textContent = "Thanks for your feedback.";
    } catch (error) {
      ratingStatus.textContent = error.message || "Could not save feedback. Try again.";
    } finally {
      ratingControls.disabled = false;
    }
  });

  feedbackCommentForm.addEventListener("submit", async (event) => {
    event.preventDefault();
    const offer = feedbackOffer;
    const feedbackText = feedbackCommentInput.value.trim();
    if (!offer || !feedbackText || offer.commentSubmitted || feedbackCommentButton.disabled) return;

    feedbackCommentButton.disabled = true;
    feedbackCommentInput.disabled = true;
    feedbackCommentStatus.textContent = "Sending your note…";
    try {
      const response = await fetch(`${api}/strangers/${offer.groupId}/feedback-text`, {
        method: "POST",
        headers,
        body: JSON.stringify({ feedback_round: offer.feedbackRound, feedback_text: feedbackText }),
      });
      const result = await response.json().catch(() => ({}));
      if (!response.ok) {
        throw new Error(typeof result.detail === "string" ? result.detail : "Could not send your note. Try again.");
      }
      offer.commentSubmitted = true;
      feedbackCommentButton.hidden = true;
      feedbackCommentStatus.textContent = "Thanks. Your note was sent to the developers.";
    } catch (error) {
      feedbackCommentInput.disabled = false;
      feedbackCommentStatus.textContent = error.message || "Could not send your note. Try again.";
    } finally {
      feedbackCommentButton.disabled = false;
    }
  });

  function offerFeedback(groupId, feedbackRound) {
    if (!Number.isInteger(feedbackRound) || feedbackRound < 0) return;
    if (feedbackOffer?.groupId === groupId && feedbackOffer.feedbackRound === feedbackRound) return;
    feedbackOffer = { groupId, feedbackRound, rated: false, commentSubmitted: false };
    feedback.hidden = false;
    ratingControls.hidden = false;
    ratingControls.disabled = false;
    ratingStatus.textContent = "";
    feedbackCommentInput.value = "";
    feedbackCommentInput.disabled = false;
    feedbackCommentButton.hidden = false;
    feedbackCommentButton.disabled = false;
    feedbackCommentStatus.textContent = "";
    clearTimeout(matchTimer);
  }

  function schedulePoll(search, start) {
    if (currentSearch === search) {
      search.timer = setTimeout(() => poll(search, start), 1800 + Math.random() * 400);
    }
  }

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
      if (currentSearch !== search) {
        cancel(search);
        return;
      }
      if (response.status === 429 || response.status >= 500) {
        schedulePoll(search, start);
        return;
      }
      if (response.status === 404) {
        throw new Error("Stranger matching is unavailable on this server.");
      }
      const result = await response.json();
      if (currentSearch !== search) {
        cancel(search);
        return;
      }
      if (!response.ok) throw new Error(typeof result.detail === "string" ? result.detail : "Could not start the search.");
      if (result.left_chat) offerFeedback(result.left_chat.group_id, result.left_chat.feedback_round);
      if (result.status === "matched") {
        showMatch(result.group_id);
        return;
      }
      if (result.status === "expired") {
        finishSearch(search, "No stranger joined in time.", true);
        return;
      }
      if (result.status === "inactive") {
        finishSearch(search, "This search is no longer active.", true);
        return;
      }
      if (result.status !== "waiting") throw new Error("The search ended. Start a new search to try again.");
      schedulePoll(search, false);
    } catch (error) {
      if (currentSearch !== search) return;
      if (error instanceof TypeError || error.name === "TimeoutError" || error.name === "AbortError") {
        schedulePoll(search, start);
        return;
      }
      finishSearch(search, error.message || "Could not find a chat.", true);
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
    const { groupId, feedbackRound, ended = false } = event.detail;
    offerFeedback(groupId, feedbackRound);
    if (ended) roomEnded = true;
    if (dialog.open || currentSearch || (previousGroup === groupId && !ended)) return;
    previousGroup = groupId;
    status.classList.remove("is-searching");
    status.textContent = ended ? "Chat ended." : "Stranger left the chat.";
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
