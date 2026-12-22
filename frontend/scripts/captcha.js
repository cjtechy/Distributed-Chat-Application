(function () {
  "use strict";

  window.setupSignInCaptcha = function (apiBase) {
    const image = document.getElementById("signin-captcha-image");
    const answer = document.getElementById("signin-captcha-answer");
    const refresh = document.getElementById("signin-captcha-refresh");
    const status = document.getElementById("signin-captcha-status");
    let id = "";

    async function start() {
      if (refresh.disabled || id) return;
      refresh.disabled = true;
      answer.disabled = true;
      answer.value = "";
      image.hidden = true;
      refresh.textContent = "New image";
      status.textContent = "Connecting to the server…";
      try {
        const response = await fetch(apiBase + "/captcha", { cache: "no-store" });
        if (response.status === 404) {
          status.textContent = "Sign-in is unavailable on this server.";
          refresh.textContent = "Retry connection";
          return;
        }
        if (response.status === 429) {
          status.textContent = "Too many requests. Wait a moment, then try again.";
          refresh.textContent = "Retry connection";
          return;
        }
        if (!response.ok) throw new Error("Connection failed");
        const data = await response.json().catch(() => null);
        if (typeof data?.id !== "string" || !data.id || typeof data.image !== "string" || !data.image) {
          status.textContent = "The server could not load the sign-in image.";
          refresh.textContent = "Retry connection";
          return;
        }
        image.src = "data:image/png;base64," + data.image;
        image.hidden = false;
        answer.disabled = false;
        status.textContent = "";
        id = data.id;
      } catch {
        status.textContent = "Could not connect to the server. Try again.";
        refresh.textContent = "Retry connection";
      } finally {
        refresh.disabled = false;
      }
    }

    function reset() {
      id = "";
      return start();
    }

    answer.addEventListener("input", () => {
      const uppercase = answer.value.toUpperCase();
      if (answer.value === uppercase) return;
      const { selectionStart, selectionEnd, selectionDirection } = answer;
      answer.value = uppercase;
      answer.setSelectionRange(selectionStart, selectionEnd, selectionDirection);
    });
    refresh.addEventListener("click", reset);
    return {
      start,
      isReady() {
        return Boolean(id);
      },
      takeAnswer() {
        const text = answer.value.trim().toUpperCase();
        if (!id || !text) {
          start();
          if (!answer.disabled) answer.focus();
          return null;
        }
        const proof = { captcha_id: id, captcha_answer: text };
        id = "";
        refresh.disabled = true;
        answer.disabled = true;
        return proof;
      },
      reset() {
        refresh.disabled = false;
        return reset();
      },
    };
  };
})();
