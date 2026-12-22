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
      status.textContent = "Loading CAPTCHA…";
      try {
        const response = await fetch(apiBase + "/captcha");
        const data = await response.json();
        if (!response.ok || !data.id || !data.image) {
          throw new Error(typeof data.detail === "string" ? data.detail : "CAPTCHA could not load.");
        }
        image.src = "data:image/png;base64," + data.image;
        image.hidden = false;
        answer.disabled = false;
        status.textContent = "";
        id = data.id;
      } catch (error) {
        status.textContent = (error.message || "CAPTCHA could not load.") + " Select New image to retry.";
      } finally {
        refresh.disabled = false;
      }
    }

    function reset() {
      id = "";
      return start();
    }

    refresh.addEventListener("click", reset);
    return {
      start,
      takeAnswer() {
        const text = answer.value.trim();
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
