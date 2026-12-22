(function () {
  "use strict";

  const guestForm = document.getElementById("guest-form");
  const guestTerms = document.getElementById("guest-terms");
  const guestButton = document.getElementById("guest-submit");
  if (!guestForm || !guestTerms || !guestButton || !window.APP_CONFIG) return;

  const API_BASE = window.APP_CONFIG.API_BASE;
  const guestStorageKey = "chat:guest:" + API_BASE;
  const errorEl = document.getElementById("auth-error");
  let busy = false;

  function safeNext(raw) {
    if (!raw || !raw.startsWith("/") || raw.startsWith("//") || raw.includes("\\")) return "/console";
    const url = new URL(raw, window.location.origin);
    if (url.origin !== window.location.origin || url.pathname.startsWith("//")) return "/console";
    return url.pathname + url.search + url.hash;
  }

  const next = safeNext(new URLSearchParams(window.location.search).get("next"));

  function hasActiveSession() {
    const token = localStorage.getItem("token");
    if (!token || !localStorage.getItem("username")) return false;
    try {
      const payload = token.split(".")[1].replace(/-/g, "+").replace(/_/g, "/");
      return JSON.parse(atob(payload)).exp * 1000 > Date.now();
    } catch {
      return false;
    }
  }

  if (hasActiveSession()) {
    window.location.replace(next);
    return;
  }

  for (const key of ["token", "username", "is_admin"]) localStorage.removeItem(key);

  function guestProfile() {
    try {
      const profile = JSON.parse(localStorage.getItem(guestStorageKey));
      if (typeof profile?.secret === "string" && /^[0-9a-f]{64}$/.test(profile.secret) &&
          (profile.username === undefined || /^guest_[0-9a-f]{24}$/.test(profile.username))) {
        return profile;
      }
    } catch {
      // A missing or corrupt profile can be replaced on the next guest sign-in.
    }
    return null;
  }

  function randomHex(size) {
    const bytes = window.crypto.getRandomValues(new Uint8Array(size));
    return Array.from(bytes, (byte) => byte.toString(16).padStart(2, "0")).join("");
  }

  function getOrCreateGuest() {
    const previous = guestProfile();
    if (previous) return previous;
    const profile = { secret: randomHex(32) };
    localStorage.setItem(guestStorageKey, JSON.stringify(profile));
    return profile;
  }

  function updateGuestButton() {
    if (!guestButton) return;
    const profile = guestProfile();
    guestButton.textContent = profile?.username ? "Continue as " + profile.username : "Continue as a guest";
  }

  function showError(message) {
    errorEl.textContent = message;
    errorEl.classList.toggle("visible", Boolean(message));
  }

  function setBusy(value) {
    busy = value;
    if (guestButton) guestButton.disabled = value;
    if (guestTerms) guestTerms.disabled = value;
  }

  async function authenticate(payload, saveProfile) {
    const response = await fetch(API_BASE + "/guest", {
      method: "POST",
      credentials: "include",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
    }).catch(() => {
      throw new Error("Could not connect to the server. Try again.");
    });
    const data = await response.json().catch(() => ({}));
    if (!response.ok) {
      let message = typeof data.detail === "string" ? data.detail : "Could not sign in. Try again.";
      if (response.status === 429) message = "Too many attempts. Try again shortly.";
      if (response.status === 404) message = "Sign-in is unavailable on this server.";
      const error = new Error(message);
      error.status = response.status;
      throw error;
    }
    if (typeof data.access_token !== "string" || typeof data.username !== "string") {
      throw new Error("The server did not return a sign-in session.");
    }
    saveProfile(data);
    localStorage.setItem("token", data.access_token);
    localStorage.setItem("username", data.username);
    localStorage.setItem("is_admin", data.is_admin ? "true" : "false");
    window.location.replace(next);
  }

  guestTerms.checked = false;
  updateGuestButton();
  const captcha = window.setupSignInCaptcha(API_BASE);
  captcha.start();
  guestForm.addEventListener("submit", async (event) => {
    event.preventDefault();
    if (busy) return;
    showError("");
    if (!guestTerms.checked) {
      showError("Accept the Terms and Conditions to continue.");
      guestTerms.focus();
      return;
    }
    const captchaAnswer = captcha.takeAnswer();
    if (!captchaAnswer) {
      if (captcha.isReady()) showError("Complete the CAPTCHA to continue.");
      return;
    }
    setBusy(true);
    guestButton.textContent = "Signing in…";
    let profile;
    try {
      profile = navigator.locks
        ? await navigator.locks.request(guestStorageKey, getOrCreateGuest)
        : getOrCreateGuest();
      await authenticate({
        username: profile.username,
        secret: profile.secret,
        accepted_terms_version: guestTerms.value,
        ...captchaAnswer,
      }, (session) => {
        const claims = JSON.parse(atob(session.access_token.split(".")[1].replace(/-/g, "+").replace(/_/g, "/")));
        const migrate = profile.username === session.username &&
          (profile.accountId === undefined || (profile.accountId === claims.guest_id && profile.migrate));
        localStorage.setItem(guestStorageKey, JSON.stringify({
          username: session.username, secret: profile.secret, accountId: claims.guest_id, migrate,
        }));
      });
    } catch (error) {
      if (error.status === 401 && guestProfile()?.secret === profile?.secret) {
        localStorage.removeItem(guestStorageKey);
        showError("This guest account is unavailable. Generate a new username to continue.");
      } else {
        showError(error.message || "Could not sign in. Try again.");
      }
    } finally {
      setBusy(false);
      updateGuestButton();
      captcha.reset();
    }
  });
})();
